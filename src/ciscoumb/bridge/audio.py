"""WAV conversion in pure Python.

Unity Connection records G.711 by default, which browsers and many phones will
not play from a WAV file, so voicemails are widened to 16-bit PCM by default.
The other direction turns whatever a mail client attaches into 8 kHz mu-law,
which every Unity Connection recording format setting can take in.

The `wave` module cannot read G.711 files and `audioop` left the standard
library in Python 3.13, so the RIFF chunks and the codecs are handled here.
"""

from __future__ import annotations

import array
import struct
import sys
from dataclasses import dataclass

FORMAT_PCM = 1
FORMAT_ALAW = 6
FORMAT_MULAW = 7
FORMAT_EXTENSIBLE = 0xFFFE


class AudioError(Exception):
    pass


@dataclass
class Wav:
    format_tag: int
    channels: int
    rate: int
    bits: int
    frames: bytes


def parse_wav(data: bytes) -> Wav:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise AudioError("not a WAV file")
    position = 12
    fmt = None
    try:
        while position + 8 <= len(data):
            chunk, size = struct.unpack_from("<4sI", data, position)
            start = position + 8
            if chunk == b"fmt " and size >= 16:
                tag, channels, rate, _, _, bits = struct.unpack_from("<HHIIHH", data, start)
                if tag == FORMAT_EXTENSIBLE and size >= 26:
                    tag = struct.unpack_from("<H", data, start + 24)[0]
                fmt = (tag, channels, rate, bits)
            elif chunk == b"data":
                if fmt is None:
                    raise AudioError("WAV data before format chunk")
                return Wav(*fmt, data[start : start + size])
            position = start + size + (size & 1)
    except struct.error as err:
        raise AudioError("WAV file is truncated") from err
    raise AudioError("WAV file has no audio data")


def _mulaw_table() -> list:
    table = []
    for value in range(256):
        value = ~value & 0xFF
        sample = (((value & 0x0F) << 3) + 0x84) << ((value & 0x70) >> 4)
        table.append(0x84 - sample if value & 0x80 else sample - 0x84)
    return table


def _alaw_table() -> list:
    table = []
    for value in range(256):
        value ^= 0x55
        sample = (value & 0x0F) << 4
        segment = (value & 0x70) >> 4
        sample = sample + 8 if segment == 0 else (sample + 0x108) << (segment - 1)
        table.append(sample if value & 0x80 else -sample)
    return table


MULAW = _mulaw_table()
ALAW = _alaw_table()


def duration_seconds(data: bytes) -> float:
    """Length of a WAV file from its header, without decoding anything."""
    wav = parse_wav(data)
    if wav.channels < 1 or wav.rate < 1:
        raise AudioError("WAV header is invalid")
    # G.711 is one byte per sample whatever the header claims, as _samples reads it.
    width = 1 if wav.format_tag in (FORMAT_MULAW, FORMAT_ALAW) else max(wav.bits // 8, 1)
    return len(wav.frames) / (width * wav.channels * wav.rate)


def _samples(wav: Wav) -> array.array:
    """Decoded 16-bit samples, channels still interleaved.

    An array, because a list of Python integers takes about 20 times the memory.
    """
    if wav.format_tag == FORMAT_MULAW:
        return array.array("h", (MULAW[byte] for byte in wav.frames))
    if wav.format_tag == FORMAT_ALAW:
        return array.array("h", (ALAW[byte] for byte in wav.frames))
    if wav.format_tag != FORMAT_PCM:
        raise AudioError(f"unsupported WAV format {wav.format_tag}")
    if wav.bits == 8:
        return array.array("h", ((byte - 128) << 8 for byte in wav.frames))
    if wav.bits == 16:
        count = len(wav.frames) // 2
        samples = array.array("h", wav.frames[: count * 2])
        if sys.byteorder == "big":
            samples.byteswap()
        return samples
    if wav.bits in (24, 32):
        size = wav.bits // 8
        return array.array(
            "h",
            (
                int.from_bytes(wav.frames[i + size - 2 : i + size], "little", signed=True)
                for i in range(0, len(wav.frames) - size + 1, size)
            ),
        )
    raise AudioError(f"unsupported WAV sample size {wav.bits}")


def _write_wav(tag: int, channels: int, rate: int, bits: int, frames: bytes) -> bytes:
    block = channels * bits // 8
    pad = b"\0" if len(frames) & 1 else b""
    return (
        b"RIFF"
        + struct.pack("<I", 36 + len(frames) + len(pad))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, tag, channels, rate, rate * block, block, bits)
        + b"data"
        + struct.pack("<I", len(frames))
        + frames
        + pad
    )


def _pcm_bytes(samples: array.array) -> bytes:
    if sys.byteorder == "big":
        samples = samples[:]
        samples.byteswap()
    return samples.tobytes()


def to_pcm16(data: bytes) -> bytes:
    """16-bit PCM copy of a G.711 file. Anything else comes back unchanged."""
    try:
        wav = parse_wav(data)
    except AudioError:
        return data
    if wav.format_tag not in (FORMAT_MULAW, FORMAT_ALAW):
        return data
    return _write_wav(FORMAT_PCM, wav.channels, wav.rate, 16, _pcm_bytes(_samples(wav)))


def _encode_mulaw(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0
    magnitude = min(-sample if sample < 0 else sample, 32635) + 0x84
    exponent = 7
    mask = 0x4000
    while exponent > 0 and not magnitude & mask:
        exponent -= 1
        mask >>= 1
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def to_mulaw_8k(data: bytes) -> bytes:
    """Mono 8 kHz mu-law WAV from any PCM or G.711 WAV file."""
    wav = parse_wav(data)
    if wav.channels < 1 or wav.rate < 1:
        raise AudioError("WAV header is invalid")
    if wav.format_tag == FORMAT_MULAW and wav.channels == 1 and wav.rate == 8000 and wav.frames:
        return data
    samples = _samples(wav)
    channels = wav.channels
    if channels > 1:
        samples = array.array(
            "h",
            (
                sum(samples[i : i + channels]) // channels
                for i in range(0, len(samples) - channels + 1, channels)
            ),
        )
    if wav.rate != 8000:
        # Average over each output sample: a crude low-pass, good enough for speech.
        step = wav.rate / 8000
        count = int(len(samples) / step)
        resampled = array.array("h")
        for index in range(count):
            start = int(index * step)
            stop = max(start + 1, int((index + 1) * step))
            window = samples[start:stop]
            resampled.append(sum(window) // len(window))
        samples = resampled
    frames = bytes(_encode_mulaw(sample) for sample in samples)
    if not frames:
        raise AudioError("WAV file has no audio data")
    return _write_wav(FORMAT_MULAW, 1, 8000, 8, frames)
