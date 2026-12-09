"""Opus encoder bitrate for voice playback, following the voice channel's bitrate.

Discord relays a bot's Opus packets as sent: the channel bitrate is the setting
Discord apps use for their own microphones, and it is not applied to (nor
re-encoded for) bot audio. So the encoder uses the channel's full bitrate when
it is high, and keeps the 128 kbps floor in lower channels (default 64 kbps)
instead of lowering quality.
"""
from __future__ import annotations

from modules.ffmpeg_log_filter import FastPCMVolumeTransformer

# Bits per second. The floor is py-cord's default encoder bitrate.
MIN_ENCODER_BITRATE = 128_000
# Opus cannot exceed 510 kbps with 20ms frames (1275-byte packets).
MAX_ENCODER_BITRATE = 510_000
# Re-check the channel once a second (50 frames of 20ms).
BITRATE_CHECK_FRAMES = 50


def channel_bitrate(voice_client) -> int | None:
    """The voice channel's bitrate in bits per second, if known."""
    channel = getattr(voice_client, 'channel', None)
    bitrate = getattr(channel, 'bitrate', None)
    return bitrate if isinstance(bitrate, int) and bitrate > 0 else None


def encoder_bitrate(voice_client) -> int:
    """The bitrate (bps) the bot encodes and sends at for this voice client."""
    target = max(MIN_ENCODER_BITRATE, channel_bitrate(voice_client) or 0)
    return min(target, MAX_ENCODER_BITRATE)


class ChannelBitrateSource(FastPCMVolumeTransformer):
    """Volume transform that also keeps the voice client's Opus encoder at encoder_bitrate().

    read() runs on the voice player thread right before the frame is encoded, so
    changing the encoder here cannot race with an encode in progress. Checked
    every second, so a channel bitrate change or a move to another channel
    applies mid-song.
    """

    def __init__(self, original, volume: float, voice_client) -> None:
        super().__init__(original, volume=volume)
        self._voice_client = voice_client
        self._applied_bitrate: int | None = None
        self._frames_until_check = 0

    def read(self) -> bytes:
        self._frames_until_check -= 1
        if self._frames_until_check <= 0:
            self._frames_until_check = BITRATE_CHECK_FRAMES
            self._sync_encoder_bitrate()
        return super().read()

    def _sync_encoder_bitrate(self) -> None:
        encoder = getattr(self._voice_client, 'encoder', None)
        if encoder is None:
            return
        target = encoder_bitrate(self._voice_client)
        if target == self._applied_bitrate:
            return
        self._applied_bitrate = target
        try:
            # py-cord's set_bitrate takes "kbps" and multiplies by 1024.
            encoder.set_bitrate(round(target / 1024))
        except Exception as error:
            print(f"[WARNING] Failed to set the voice encoder bitrate to {target}bps: {error}")
