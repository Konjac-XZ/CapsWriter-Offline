"""Wire constants shared by the command loop and snapshot handlers."""

from typing import Any

GUI_PROTOCOL_VERSION = 2
COMMAND_MARKER = "CW_COMMAND:"
GUI_PROTOCOL_ENV = "CAPSWRITER_GUI_PROTOCOL"

Payload = dict[str, Any]
