"""Recorded audio is accepted by its bytes; anything else stays refused.

Voice input records on the device (WebM in Chrome and Firefox, MP4 in Safari)
or arrives as a Telegram voice note (OGG/Opus), and the upload preflight
refused every audio type as unknown. The audio branch accepts the four common
containers only when the leading bytes are that container, so a declared audio
type cannot carry something else past the preflight, and every other unknown
type is still refused.
"""
from __future__ import annotations

import asyncio

import pytest

from kdcube_ai_app.infra.gateway.safe_preflight import PreflightConfig, preflight_async, sniff_audio

PAD = b"\x00" * 256

# The leading bytes each encoder writes (checked against ffmpeg and browser recordings).
OGG = b"OggS\x00\x02" + PAD
WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\x82\x84webm\x42\x87\x81\x04" + PAD
MP4 = b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00M4A isommp42" + PAD
MP4_SAFARI = b"\x00\x00\x00\x18ftypiso5\x00\x00\x02\x00iso5" + PAD
WAV = b"RIFF\x24\x08\x00\x00WAVEfmt " + PAD


def _check(payload: bytes, filename: str, hint: str | None, **config):
    return asyncio.run(preflight_async(payload, filename, hint, PreflightConfig(av_scan=False, **config)))


@pytest.mark.parametrize(
    "payload, filename, hint, container",
    [
        (OGG, "voice.ogg", "audio/ogg", "ogg"),
        (OGG, "voice.oga", "audio/opus", "ogg"),
        (WEBM, "rec.webm", "audio/webm;codecs=opus", "webm"),
        (WEBM, "rec.webm", "video/webm", "webm"),  # mimetypes guesses video/webm from the extension
        (MP4, "rec.m4a", "audio/mp4", "mp4"),
        (MP4_SAFARI, "rec.mp4", "audio/mp4", "mp4"),
        (WAV, "clip.wav", "audio/x-wav", "wav"),
        (OGG, "upload.bin", None, "ogg"),
        (WAV, "upload", "application/octet-stream", "wav"),
    ],
)
def test_each_supported_container_is_accepted_by_its_bytes(payload, filename, hint, container):
    result = _check(payload, filename, hint)
    assert result.allowed, list(result.reasons)
    assert result.meta["type"] == "audio"
    assert result.meta["container"] == container
    assert result.meta["mime"] == {"ogg": "audio/ogg", "webm": "audio/webm", "mp4": "audio/mp4", "wav": "audio/wav"}[container]


@pytest.mark.parametrize(
    "payload",
    [b"hello, this is text\n", b"\x89PNG\r\n\x1a\n" + PAD, b"%PDF-1.7\n" + PAD, b"PK\x03\x04" + PAD, b"\x00" * 64],
)
def test_an_audio_claim_whose_bytes_are_not_audio_is_refused(payload):
    result = _check(payload, "voice.ogg", "audio/ogg")
    assert not result.allowed
    assert any("not a supported container" in reason for reason in result.reasons), list(result.reasons)


def test_audio_over_the_cap_is_refused():
    result = _check(OGG + b"\x00" * 2048, "voice.ogg", "audio/ogg", audio_max_bytes=1024)
    assert not result.allowed
    assert any(reason.startswith("Audio too large") for reason in result.reasons)


def test_policy_can_turn_audio_off():
    result = _check(OGG, "voice.ogg", "audio/ogg", allow_audio=False)
    assert not result.allowed
    assert result.reasons == ["Audio not allowed by policy"]


@pytest.mark.parametrize(
    "payload, hint",
    [
        (b"\x00\x00\x00\x18ftypavc1\x00\x00\x00\x00" + PAD, "video/mp4"),  # an MP4 brand that is not an audio recording
        (b"\x7fELF" + PAD, "application/octet-stream"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x82\x88matroska" + PAD, "video/x-matroska"),  # Matroska that is not WebM
    ],
)
def test_other_unknown_types_are_still_refused(payload, hint):
    result = _check(payload, "file", hint)
    assert not result.allowed
    assert any(reason.startswith("Unsupported or unknown type") for reason in result.reasons), list(result.reasons)


def test_sniff_audio_recognizes_only_the_four_containers():
    assert [sniff_audio(x) for x in (OGG, WEBM, MP4, MP4_SAFARI, WAV)] == ["ogg", "webm", "mp4", "mp4", "wav"]
    assert sniff_audio(b"ID3\x03\x00" + PAD) is None  # MP3 is not admitted
    assert sniff_audio(b"") is None


# A video track in each general container (the bytes a muxer writes for it).
MP4_VIDEO = (b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + PAD
             + b"\x00\x00\x00\x21hdlr\x00\x00\x00\x00\x00\x00\x00\x00vide" + b"\x00" * 12 + b"VideoHandler")
MP4_AUDIO_TRACK = (b"\x00\x00\x00\x1cftypM4A \x00\x00\x02\x00M4A isommp42" + PAD
                   + b"\x00\x00\x00\x21hdlr\x00\x00\x00\x00\x00\x00\x00\x00soun" + b"\x00" * 12 + b"SoundHandler")
WEBM_VIDEO = WEBM + b"\x16\x54\xae\x6b\x8b\xae\x89\x86\x85V_VP8\x83\x81\x01" + b"\x1f\x43\xb6\x75" + PAD
# Opus frame bytes after the first Cluster may contain anything, including "V_".
WEBM_AUDIO_WITH_NOISE = WEBM + b"\x16\x54\xae\x6b\x88\xae\x86\x86\x86A_OPUS" + b"\x1f\x43\xb6\x75" + b"\x86\x85V_VP8" + PAD
OGG_THEORA = b"OggS\x00\x02" + b"\x00" * 22 + b"\x80theora" + PAD


@pytest.mark.parametrize("payload, name", [(MP4_VIDEO, "film.mp4"), (WEBM_VIDEO, "film.webm"), (OGG_THEORA, "film.ogv")])
@pytest.mark.parametrize("hint", ["video/mp4", "video/webm", "application/octet-stream", "audio/mp4", "audio/webm", None])
def test_a_container_with_a_video_track_is_refused_whatever_it_is_declared_as(payload, name, hint):
    result = _check(payload, name, hint)
    assert not result.allowed
    assert any("carries a video track" in reason for reason in result.reasons), list(result.reasons)


def test_an_audio_only_track_and_frame_noise_after_the_header_are_still_audio():
    for payload, hint in ((MP4_AUDIO_TRACK, "audio/mp4"), (WEBM_AUDIO_WITH_NOISE, "audio/webm")):
        result = _check(payload, "rec", hint)
        assert result.allowed, list(result.reasons)
        assert result.meta["type"] == "audio"
