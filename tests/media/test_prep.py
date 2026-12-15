"""T-13 媒体预处理：文本复用、音频标准化、图片坐标与失败降级。"""

from __future__ import annotations

import base64
import io
import math
import struct
import wave
from array import array
from types import SimpleNamespace

import pytest

from app.core.limits import MAX_IMAGE_BYTES
from app.pipelines.media.prep import (
    AudioDurationExceeded,
    FFmpegRequired,
    ProcessedAudio,
    ProcessedImage,
    ProcessedText,
    UnsupportedMediaFormat,
    _image_info,
    _map_box_to_original,
    prep,
    preprocess_audio,
    preprocess_image,
    preprocess_text,
)
from app.pipelines.vision import ocr as vision_ocr

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _wav_bytes(samples: list[int], *, rate: int = 16_000, channels: int = 1) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(2)
        writer.setframerate(rate)
        writer.writeframes(array("h", samples).tobytes())
    return output.getvalue()


def _sine(duration_s: float, *, rate: int, amplitude: int = 6_000) -> list[int]:
    count = int(duration_s * rate)
    return [int(amplitude * math.sin(2 * math.pi * 440 * i / rate)) for i in range(count)]


def _wav_header_only(duration_s: int) -> bytes:
    rate = 16_000
    data_size = duration_s * rate * 2
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16)
    data = b"data" + struct.pack("<I", data_size)
    body = b"WAVE" + fmt + data
    return b"RIFF" + struct.pack("<I", len(body) + data_size) + body


def _png_with_ihdr(width: int, height: int) -> bytes:
    ihdr = (
        b"IHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
    )
    return PNG_SIGNATURE + (13).to_bytes(4, "big") + ihdr + b"\x00\x00\x00\x00"


def _jpeg_with_orientation(width: int, height: int, orientation: int) -> bytes:
    tiff = (
        b"II"
        + struct.pack("<H", 42)
        + struct.pack("<I", 8)
        + struct.pack("<H", 1)
        + struct.pack("<HHI", 0x0112, 3, 1)
        + struct.pack("<H", orientation)
        + b"\x00\x00"
        + struct.pack("<I", 0)
    )
    exif = b"Exif\x00\x00" + tiff
    app1_payload = b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif
    sof_payload = (
        b"\x08"
        + struct.pack(">HH", height, width)
        + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    )
    sof = b"\xff\xc0" + struct.pack(">H", len(sof_payload) + 2) + sof_payload
    return b"\xff\xd8" + app1_payload + sof + b"\xff\xd9"


def _no_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        vision_ocr,
        "extract_text",
        lambda _data: SimpleNamespace(backend="not-implemented", blocks=[]),
    )


def test_preprocess_text_reuses_normalization_and_masks_sensitive_values() -> None:
    result = preprocess_text("  联系方式：１３８００１３８０００   卡号：6222021234567890  ")

    assert isinstance(result, ProcessedText)
    assert "138****8000" in result.text
    assert "6222****7890" in result.text
    assert result.redaction_count == 2
    assert result.metadata.sha256
    assert result.metadata.original_persisted is False


def test_preprocess_audio_downmixes_resamples_and_normalizes_peak() -> None:
    rate = 48_000
    mono = _sine(1.25, rate=rate)
    stereo = [sample for value in mono for sample in (value, value // 2)]

    result = preprocess_audio(_wav_bytes(stereo, rate=rate, channels=2))

    assert isinstance(result, ProcessedAudio)
    assert result.sample_rate == 16_000
    assert result.channels == 1
    assert result.duration_s == pytest.approx(1.25, abs=0.01)
    assert result.peak_before < 0.3
    assert result.peak_after == pytest.approx(0.95, abs=0.01)
    assert result.metadata.truncated is False
    assert "vad_segmentation_deferred_until_T25_per_ADR_0009" in result.metadata.warnings
    with wave.open(io.BytesIO(result.wav_bytes), "rb") as reader:
        assert reader.getframerate() == 16_000
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2


def test_preprocess_audio_rejects_more_than_three_minutes_without_truncating() -> None:
    with pytest.raises(AudioDurationExceeded, match="不会静默截断"):
        preprocess_audio(_wav_header_only(181))


def test_preprocess_audio_reports_ffmpeg_requirement_for_m4a() -> None:
    m4a_header = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00"

    with pytest.raises(FFmpegRequired, match="安装 FFmpeg"):
        preprocess_audio(m4a_header, ffmpeg="")


def test_preprocess_audio_rejects_unknown_container() -> None:
    with pytest.raises(UnsupportedMediaFormat, match="无法识别音频容器"):
        preprocess_audio(b"not an audio file")


def test_preprocess_image_preserves_compliant_png_and_records_ocr_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_ocr(monkeypatch)

    result = preprocess_image(PNG_1X1)

    assert isinstance(result, ProcessedImage)
    assert result.image_bytes == PNG_1X1
    assert (result.width, result.height) == (1, 1)
    assert result.orientation_corrected is False
    assert result.sensitive_regions == ()
    assert "ocr_not_configured_sensitive_regions_unavailable" in result.metadata.warnings


def test_preprocess_image_requires_ffmpeg_for_oversized_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _no_ocr(monkeypatch)
    oversized = PNG_1X1 + b"\x00" * (MAX_IMAGE_BYTES + 1)

    with pytest.raises(FFmpegRequired, match="图片需要 EXIF 纠正或缩放/压缩"):
        preprocess_image(oversized, ffmpeg="")


def test_preprocess_image_rejects_unknown_format() -> None:
    with pytest.raises(UnsupportedMediaFormat, match="不支持的图片格式"):
        preprocess_image(b"not an image")


def test_jpeg_exif_orientation_is_read_from_app1() -> None:
    image = _jpeg_with_orientation(1080, 1920, 6)

    assert _image_info(image) == ("jpeg", 1080, 1920, 6)


def test_orientation_six_maps_ocr_box_back_to_original_pixels() -> None:
    box = _map_box_to_original(
        (100, 200, 300, 100),
        original_width=1080,
        original_height=1920,
        processed_width=1920,
        processed_height=1080,
        orientation=6,
    )

    assert (box.x, box.y, box.w, box.h) == (200, 1520, 100, 300)
    assert box.coordinate_space == "original_pixels"


def test_preprocess_image_locates_phone_and_chat_text_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vision_ocr,
        "extract_text",
        lambda _data: SimpleNamespace(
            backend="test-ocr",
            blocks=[SimpleNamespace(text="联系电话 13800138000", x=10, y=20, w=80, h=12)],
        ),
    )
    image = _png_with_ihdr(200, 100)

    result = preprocess_image(image)

    assert len(result.sensitive_regions) == 1
    region = result.sensitive_regions[0]
    assert region.kind == "phone"
    assert region.masked_text.endswith("138****8000")
    assert (region.box.x, region.box.y, region.box.w, region.box.h) == (10, 20, 80, 12)
    assert result.chat_region == region.box


def test_prep_dispatches_utf8_text_and_image_magic(monkeypatch: pytest.MonkeyPatch) -> None:
    _no_ocr(monkeypatch)

    text_result = prep("你好  13800138000")
    image_result = prep(PNG_1X1)

    assert isinstance(text_result, ProcessedText)
    assert isinstance(image_result, ProcessedImage)
    assert "138****8000" in text_result.text
