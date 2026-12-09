"""Opus encoder bitrate for voice playback, following the song's own bitrate.

Every song is decoded and re-encoded to Opus for Discord. Encoding above the
source's bitrate cannot add quality, so the encoder sends at the source's
measured bitrate (song['bitrate'], kbps), up to 320 kbps. The voice
channel's bitrate setting is not used.
"""
from __future__ import annotations

from modules.ffmpeg_log_filter import FastPCMVolumeTransformer

# Bits per second. Used when the source's bitrate is unknown (py-cord's default).
DEFAULT_ENCODER_BITRATE = 128_000
# py-cord's Encoder.set_bitrate accepts 16 to 512 "kbps".
MIN_ENCODER_BITRATE = 16_000
# Upper limit for high-bitrate and lossless sources (Opus itself allows up to 510 kbps).
MAX_ENCODER_BITRATE = 320_000


def encoder_bitrate(source_kbps) -> int:
    """The bitrate (bps) the bot encodes and sends a song at, from its source bitrate in kbps."""
    try:
        source = int(source_kbps) * 1000 if source_kbps else 0
    except (TypeError, ValueError):
        source = 0
    if source <= 0:
        return DEFAULT_ENCODER_BITRATE
    return max(MIN_ENCODER_BITRATE, min(source, MAX_ENCODER_BITRATE))


class SourceBitrateSource(FastPCMVolumeTransformer):
    """Volume transform that also sets the voice client's Opus encoder to the song's bitrate.

    The encoder belongs to the voice client and is reused for every song, so each
    song sets it again. read() runs on the voice player thread right before the
    frame is encoded, so changing the encoder here cannot race with an encode in
    progress.
    """

    def __init__(self, original, volume: float, voice_client, source_kbps) -> None:
        super().__init__(original, volume=volume)
        self._voice_client = voice_client
        self._target_bitrate = encoder_bitrate(source_kbps)
        self._bitrate_applied = False

    def read(self) -> bytes:
        if not self._bitrate_applied:
            self._apply_encoder_bitrate()
        return super().read()

    def _apply_encoder_bitrate(self) -> None:
        encoder = getattr(self._voice_client, 'encoder', None)
        if encoder is None:
            return  # VoiceClient.play creates it before playback; retried on the next frame.
        self._bitrate_applied = True
        try:
            # py-cord's set_bitrate takes "kbps" and multiplies by 1024.
            encoder.set_bitrate(round(self._target_bitrate / 1024))
        except Exception as error:
            print(f"[WARNING] Failed to set the voice encoder bitrate to {self._target_bitrate}bps: {error}")
