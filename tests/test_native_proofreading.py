"""Keep native editors free of Windows proofreading and prediction."""

from pathlib import Path
import xml.etree.ElementTree as ET


def test_native_editor_defaults_disable_proofreading():
    app = Path(__file__).resolve().parents[1] / "winui/CapsWriter.WinUI/App.xaml"
    ns = {"ui": "http://schemas.microsoft.com/winfx/2006/xaml/presentation"}
    styles = ET.parse(app).findall(".//ui:Style", ns)
    key = "{http://schemas.microsoft.com/winfx/2006/xaml}Key"
    shared = next(
        style
        for style in styles
        if style.get(key) == "ProofreadingDisabledTextBoxStyle"
    )
    implicit = {
        style.get("TargetType"): style for style in styles if key not in style.attrib
    }
    assert implicit["TextBox"].get("BasedOn") == (
        "{StaticResource ProofreadingDisabledTextBoxStyle}"
    )
    for style in (shared, implicit["RichEditBox"]):
        values = {node.get("Property"): node.get("Value") for node in style}
        assert values["IsSpellCheckEnabled"] == "False"
        assert values["IsTextPredictionEnabled"] == "False"
    search = {
        node.get("Property"): node.get("Value") for node in implicit["AutoSuggestBox"]
    }
    assert search["TextBoxStyle"] == "{StaticResource ProofreadingDisabledTextBoxStyle}"
