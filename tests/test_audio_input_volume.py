from unittest.mock import Mock, call

from src.audio.input_volume import maximize_input_volumes


def test_all_endpoints_and_channels_continue_after_individual_failures():
    volumes = [Mock(), Mock(), Mock()]
    volumes[0].GetChannelCount.return_value = 1
    volumes[1].GetChannelCount.return_value = 3
    volumes[2].GetChannelCount.return_value = 2
    volumes[0].SetMasterVolumeLevelScalar.side_effect = RuntimeError("unsupported")
    volumes[1].SetChannelVolumeLevelScalar.side_effect = [
        RuntimeError("failed"),
        None,
        None,
    ]
    endpoints = [Mock() for _ in volumes]
    for endpoint, volume in zip(endpoints, volumes):
        endpoint.Activate.return_value.QueryInterface.return_value = volume
    enumerator = Mock()
    collection = enumerator.EnumAudioEndpoints.return_value
    collection.GetCount.return_value = len(endpoints)
    collection.Item.side_effect = endpoints

    maximize_input_volumes(enumerator)

    enumerator.EnumAudioEndpoints.assert_called_once_with(1, 1)
    for volume, count in zip(volumes, [1, 3, 2]):
        volume.SetMasterVolumeLevelScalar.assert_called_once_with(1.0, None)
        assert volume.SetChannelVolumeLevelScalar.call_args_list == [
            call(channel, 1.0, None) for channel in range(count)
        ]
