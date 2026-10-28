"""Set Windows capture endpoint master and channel volumes."""

import logging

import comtypes
from pycaw.pycaw import IAudioEndpointVolume

from src.audio.default_input import ACTIVE_DEVICE_STATE

_LOGGER = logging.getLogger("capswriter.audio.input_volume")


def maximize_input_volumes(enumerator) -> None:
    """Best effort for every active capture endpoint, including unselected ones."""
    try:
        endpoints = enumerator.EnumAudioEndpoints(1, ACTIVE_DEVICE_STATE)
        count = endpoints.GetCount()
    except Exception:
        _LOGGER.warning("枚举麦克风音量端点失败", exc_info=True)
        return
    for index in range(count):
        endpoint_id = f"index={index}"
        try:
            endpoint = endpoints.Item(index)
            endpoint_id = endpoint.GetId()
            interface = endpoint.Activate(
                IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None
            )
            volume = interface.QueryInterface(IAudioEndpointVolume)
        except Exception:
            _LOGGER.warning("获取麦克风音量接口失败：%s", endpoint_id, exc_info=True)
            continue
        try:
            volume.SetMasterVolumeLevelScalar(1.0, None)
        except Exception:
            _LOGGER.warning("设置麦克风主音量失败：%s", endpoint_id, exc_info=True)
        try:
            channels = volume.GetChannelCount()
        except Exception:
            _LOGGER.warning("获取麦克风通道数失败：%s", endpoint_id, exc_info=True)
            continue
        for channel in range(channels):
            try:
                volume.SetChannelVolumeLevelScalar(channel, 1.0, None)
            except Exception:
                _LOGGER.warning(
                    "设置麦克风通道音量失败：%s channel=%s",
                    endpoint_id,
                    channel,
                    exc_info=True,
                )
        _LOGGER.debug("已处理麦克风音量：%s channels=%s", endpoint_id, channels)
