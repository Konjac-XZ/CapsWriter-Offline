"""Windows endpoint notifications; callbacks only wake the audio worker."""

from collections.abc import Callable

from pycaw.callbacks import MMNotificationClient
from pycaw.pycaw import AudioUtilities


ACTIVE_DEVICE_STATE = 1
DEVICE_FRIENDLY_NAME_FMTID = "{a45c254e-df1c-4efd-8020-67d146a850e0}"
DEVICE_FRIENDLY_NAME_PID = 14


class DefaultInputNotifications(MMNotificationClient):
    def __init__(self, wake: Callable[[], object]) -> None:
        super().__init__()
        self._wake = wake

    def on_default_device_changed(
        self, flow, flow_id, role, role_id, default_device_id
    ):
        if flow_id == 1 and role_id == 0:
            self._wake()

    def on_device_added(self, added_device_id):
        self._wake()

    def on_device_removed(self, removed_device_id):
        self._wake()

    def on_device_state_changed(self, device_id, new_state, new_state_id):
        self._wake()

    def on_property_value_changed(self, device_id, property_struct, fmtid, pid):
        if (
            pid == DEVICE_FRIENDLY_NAME_PID
            and str(fmtid).lower() == DEVICE_FRIENDLY_NAME_FMTID
        ):
            self._wake()


def get_default_input(enumerator) -> tuple[str, str]:
    endpoint = enumerator.GetDefaultAudioEndpoint(1, 0)
    device = AudioUtilities.CreateDevice(endpoint)
    return endpoint.GetId(), (device.FriendlyName if device is not None else "") or ""


def list_input_devices(enumerator) -> list[tuple[str, str]]:
    endpoints = enumerator.EnumAudioEndpoints(1, ACTIVE_DEVICE_STATE)
    devices: list[tuple[str, str]] = []
    for index in range(endpoints.GetCount()):
        endpoint = endpoints.Item(index)
        device = AudioUtilities.CreateDevice(endpoint)
        name = device.FriendlyName if device is not None else None
        devices.append((endpoint.GetId(), name or endpoint.GetId()))
    return devices
