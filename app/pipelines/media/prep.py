"""统一媒体预处理：文本清洗、音频标准化、图片方向/尺寸处理与审计元数据。

本模块只负责识别前的输入整理，不做诈骗判断，也不生成 ASR/OCR 内容。
原始素材只在内存和临时目录中短暂存在；临时目录由 TemporaryDirectory 自动清理。
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tempfile
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.limits import MAX_AUDIO_BYTES, MAX_IMAGE_BYTES, MAX_REQUEST_BYTES
from app.pipelines.text.normalize import mask_sensitive, normalize
from app.pipelines.vision import ocr as vision_ocr

TARGET_SAMPLE_RATE = 16_000
MAX_AUDIO_DURATION_SECONDS = 180
TARGET_PEAK = 0.95
FFMPEG_TIMEOUT_SECONDS = 30
MAX_IMAGE_SIDE = 4_000

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_BANK_CARD_RE = re.compile(r"(?<!\d)\d{16,19}(?!\d)")


class MediaPrepError(ValueError):
    """媒体预处理失败的基类。"""


class UnsupportedMediaFormat(MediaPrepError):
    """输入内容不是支持的媒体格式。"""


class MediaTooLarge(MediaPrepError):
    """输入或输出超过明确的体积上限。"""


class AudioNeedsConversion(MediaPrepError):
    """WAV 编码可以识别，但需要 FFmpeg 转成标准 PCM。"""


class AudioDurationExceeded(MediaPrepError):
    """音频超过单次处理时长上限；不会静默截断。"""


class FFmpegRequired(MediaPrepError):
    """当前素材需要 FFmpeg，但本机没有可用的 FFmpeg。"""


class MediaProcessingError(MediaPrepError):
    """外部工具或媒体解码过程失败。"""


@dataclass(frozen=True)
class AuditMetadata:
    """一次预处理的可审计摘要；不包含原始媒体内容。"""

    sha256: str
    source_format: str
    output_format: str
    input_bytes: int
    output_bytes: int
    warnings: tuple[str, ...] = ()
    transforms: tuple[str, ...] = ()
    truncated: bool = False
    original_persisted: bool = False


@dataclass(frozen=True)
class CoordinateBox:
    """左上角为原点的像素坐标。"""

    x: int
    y: int
    w: int
    h: int
    coordinate_space: str = "original_pixels"


@dataclass(frozen=True)
class SensitiveRegion:
    """OCR 文本块中疑似敏感号码的位置；只记录脱敏文本，不保存识别出的原文。"""

    kind: str
    box: CoordinateBox
    masked_text: str
    source_block_index: int


@dataclass(frozen=True)
class ProcessedText:
    text: str
    metadata: AuditMetadata
    redaction_count: int


@dataclass(frozen=True)
class ProcessedAudio:
    wav_bytes: bytes
    metadata: AuditMetadata
    duration_s: float
    sample_rate: int
    channels: int
    peak_before: float
    peak_after: float
    segments: tuple[Any, ...] = ()
    segmentation_status: str = "deferred"


@dataclass(frozen=True)
class ProcessedImage:
    image_bytes: bytes
    metadata: AuditMetadata
    original_width: int
    original_height: int
    width: int
    height: int
    exif_orientation: int
    orientation_corrected: bool
    chat_region: CoordinateBox | None
    sensitive_regions: tuple[SensitiveRegion, ...]
    ocr_backend: str


def _read_source(source: bytes | bytearray | str | Path, limit: int, label: str) -> tuple[bytes, str]:
    if isinstance(source, (bytes, bytearray)):
        data = bytes(source)
        name = "<bytes>"
    else:
        path = Path(source)
        try:
            with path.open("rb") as stream:
                data = stream.read(limit + 1)
        except OSError as exc:
            raise MediaProcessingError(f"无法读取{label}文件 {path}: {exc}") from exc
        name = path.name

    if len(data) > limit:
        raise MediaTooLarge(f"{label}输入超过 {limit} 字节上限，请先压缩或分段处理")
    if not data:
        raise UnsupportedMediaFormat(f"{label}内容为空")
    return data, name


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _resolve_ffmpeg(ffmpeg: str | None) -> str | None:
    if ffmpeg == "":
        return None
    if ffmpeg:
        candidate = shutil.which(ffmpeg) if os.path.basename(ffmpeg) == ffmpeg else ffmpeg
        if candidate and (os.path.isfile(candidate) or shutil.which(candidate)):
            return candidate
        return None
    return shutil.which("ffmpeg")


def _require_ffmpeg(ffmpeg: str | None, reason: str) -> str:
    executable = _resolve_ffmpeg(ffmpeg)
    if not executable:
        raise FFmpegRequired(
            f"{reason}；当前未检测到 FFmpeg。安装 FFmpeg 并加入 PATH 后重试，"
            "或先转换为 16kHz/16bit/单声道 WAV、缩小图片后再处理。"
        )
    return executable


def _run_ffmpeg(command: list[str], *, timeout: int = FFMPEG_TIMEOUT_SECONDS) -> None:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaProcessingError(f"FFmpeg 处理超时（{timeout} 秒）") from exc
    except OSError as exc:
        raise MediaProcessingError(f"无法启动 FFmpeg：{exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        message = detail[-1][:300] if detail else "没有错误详情"
        raise MediaProcessingError(f"FFmpeg 处理失败（退出码 {result.returncode}）：{message}")


def preprocess_text(text: str) -> ProcessedText:
    """复用现有文本归一化与脱敏逻辑，不另建文本处理规则。"""
    raw = text or ""
    cleaned = normalize(raw)
    masked = mask_sensitive(cleaned)
    redactions = len(_PHONE_RE.findall(cleaned)) + len(_BANK_CARD_RE.findall(cleaned))
    warnings = ("empty_text",) if not masked else ()
    metadata = AuditMetadata(
        sha256=_sha256(raw.encode("utf-8")),
        source_format="text/utf-8",
        output_format="text/utf-8",
        input_bytes=len(raw.encode("utf-8")),
        output_bytes=len(masked.encode("utf-8")),
        warnings=warnings,
        transforms=("unicode_nfkc", "whitespace_normalization", "sensitive_text_masking"),
    )
    return ProcessedText(text=masked, metadata=metadata, redaction_count=redactions)


def _audio_format(data: bytes) -> str:
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "m4a"
    if data.startswith((b"#!AMR\n", b"#!AMR-WB\n")):
        return "amr"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "mp3"
    if data.startswith(b"OggS"):
        return "ogg"
    if data.startswith(b"fLaC"):
        return "flac"
    raise UnsupportedMediaFormat("无法识别音频容器；支持 WAV、M4A、AMR、MP3、OGG、FLAC")


def _wav_info(data: bytes) -> tuple[int, int, int, int, bytes]:
    try:
        with wave.open(io.BytesIO(data), "rb") as reader:
            if reader.getcomptype() != "NONE":
                raise AudioNeedsConversion(f"WAV 压缩编码不支持：{reader.getcomptype()}")
            rate = reader.getframerate()
            channels = reader.getnchannels()
            sample_width = reader.getsampwidth()
            frame_count = reader.getnframes()
            duration = frame_count / rate if rate > 0 else 0.0
            if duration > MAX_AUDIO_DURATION_SECONDS:
                raise AudioDurationExceeded(
                    f"音频时长 {duration:.1f} 秒，超过 {MAX_AUDIO_DURATION_SECONDS} 秒上限；"
                    "请先手动分段后再上传，本工具不会静默截断。"
                )
            raw = reader.readframes(frame_count)
    except (wave.Error, EOFError) as exc:
        raise UnsupportedMediaFormat(f"不是合法 WAV：{exc}") from exc

    if rate <= 0 or channels <= 0 or channels > 8 or sample_width != 2:
        raise AudioNeedsConversion(
            f"WAV 参数不支持：采样率={rate}，声道={channels}，位深={sample_width * 8}；"
            "需要 FFmpeg 转换为 PCM 16bit。"
        )
    samples = array("h")
    samples.frombytes(raw)
    if os.sys.byteorder != "little":
        samples.byteswap()
    if len(samples) % channels:
        raise UnsupportedMediaFormat("WAV 音频帧不完整，无法安全处理")
    return rate, channels, frame_count, sample_width, samples.tobytes()


def _mono(samples: array, channels: int) -> array:
    if channels == 1:
        return samples
    result = array("h")
    for index in range(0, len(samples), channels):
        frame = samples[index : index + channels]
        result.append(int(sum(frame) / channels))
    return result


def _resample_linear(samples: array, source_rate: int, target_rate: int) -> array:
    if source_rate == target_rate or not samples:
        return samples
    target_count = max(1, round(len(samples) * target_rate / source_rate))
    last = len(samples) - 1
    output = array("h")
    for index in range(target_count):
        position = index * source_rate / target_rate
        left = min(last, int(position))
        right = min(last, left + 1)
        fraction = position - left
        value = samples[left] * (1.0 - fraction) + samples[right] * fraction
        output.append(max(-32768, min(32767, int(round(value)))))
    return output


def _normalize_peak(samples: array) -> tuple[array, float, float]:
    if not samples:
        raise UnsupportedMediaFormat("音频没有可处理的采样数据")
    peak = max(abs(value) for value in samples)
    before = peak / 32768.0
    if peak == 0:
        return samples, 0.0, 0.0
    gain = TARGET_PEAK * 32767.0 / peak
    normalized = array("h")
    for value in samples:
        normalized.append(max(-32768, min(32767, int(round(value * gain)))))
    after = max(abs(value) for value in normalized) / 32768.0
    return normalized, before, after


def _encode_wav(samples: array) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(TARGET_SAMPLE_RATE)
        writer.writeframes(samples.tobytes())
    return buffer.getvalue()


def _ffmpeg_audio(data: bytes, source_format: str, ffmpeg: str | None) -> bytes:
    executable = _require_ffmpeg(ffmpeg, f"{source_format.upper()} 需要转码")
    suffix = ".m4a" if source_format == "m4a" else f".{source_format}"
    with tempfile.TemporaryDirectory(prefix="tol-media-audio-") as directory:
        input_path = Path(directory) / f"source{suffix}"
        output_path = Path(directory) / "normalized.wav"
        input_path.write_bytes(data)
        _run_ffmpeg(
            [
                executable,
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(input_path),
                "-map",
                "0:a:0",
                "-vn",
                "-t",
                str(MAX_AUDIO_DURATION_SECONDS + 1),
                "-ac",
                "1",
                "-ar",
                str(TARGET_SAMPLE_RATE),
                "-c:a",
                "pcm_s16le",
                str(output_path),
            ]
        )
        try:
            return output_path.read_bytes()
        except OSError as exc:
            raise MediaProcessingError(f"FFmpeg 未生成 WAV 输出：{exc}") from exc


def preprocess_audio(
    source: bytes | bytearray | str | Path,
    *,
    ffmpeg: str | None = None,
) -> ProcessedAudio:
    """音频容器识别、可选转码、16kHz 单声道和峰值归一化。

    超过 180 秒会明确报错，不截断。静音切段按 ADR-0009 暂不在本任务实现，
    等真实 ASR/VAD 契约（T-25）就绪后再接入。
    """
    data, _name = _read_source(source, MAX_AUDIO_BYTES, "音频")
    source_format = _audio_format(data)
    transforms: list[str] = []

    if source_format == "wav":
        try:
            rate, channels, _frames, _width, raw = _wav_info(data)
        except AudioNeedsConversion:
            converted = _ffmpeg_audio(data, source_format, ffmpeg)
            rate, channels, _frames, _width, raw = _wav_info(converted)
            transforms.append("ffmpeg_pcm_conversion")
    else:
        converted = _ffmpeg_audio(data, source_format, ffmpeg)
        rate, channels, _frames, _width, raw = _wav_info(converted)
        transforms.append(f"ffmpeg_{source_format}_to_wav")

    samples = array("h")
    samples.frombytes(raw)
    if os.sys.byteorder != "little":
        samples.byteswap()
    if channels != 1:
        samples = _mono(samples, channels)
        transforms.append("downmix_to_mono")
    if rate != TARGET_SAMPLE_RATE:
        samples = _resample_linear(samples, rate, TARGET_SAMPLE_RATE)
        transforms.append("resample_to_16000hz")
    samples, peak_before, peak_after = _normalize_peak(samples)
    transforms.append("peak_normalization")

    output = _encode_wav(samples)
    duration_s = round(len(samples) / TARGET_SAMPLE_RATE, 3)
    warnings = ("vad_segmentation_deferred_until_T25_per_ADR_0009",)
    metadata = AuditMetadata(
        sha256=_sha256(data),
        source_format=source_format,
        output_format="wav/pcm_s16le/16000hz/mono",
        input_bytes=len(data),
        output_bytes=len(output),
        warnings=warnings,
        transforms=tuple(transforms),
    )
    return ProcessedAudio(
        wav_bytes=output,
        metadata=metadata,
        duration_s=duration_s,
        sample_rate=TARGET_SAMPLE_RATE,
        channels=1,
        peak_before=round(peak_before, 6),
        peak_after=round(peak_after, 6),
    )


def _tiff_orientation(data: bytes) -> int:
    if len(data) < 8 or data[:2] not in (b"II", b"MM"):
        return 1
    endian = "little" if data[:2] == b"II" else "big"
    if int.from_bytes(data[2:4], endian) != 42:
        return 1
    offset = int.from_bytes(data[4:8], endian)
    if offset + 2 > len(data):
        return 1
    count = int.from_bytes(data[offset : offset + 2], endian)
    for index in range(count):
        entry = offset + 2 + index * 12
        if entry + 12 > len(data):
            return 1
        tag = int.from_bytes(data[entry : entry + 2], endian)
        field_type = int.from_bytes(data[entry + 2 : entry + 4], endian)
        field_count = int.from_bytes(data[entry + 4 : entry + 8], endian)
        if tag == 0x0112 and field_type == 3 and field_count == 1:
            value = int.from_bytes(data[entry + 8 : entry + 10], endian)
            return value if 1 <= value <= 8 else 1
    return 1


def _jpeg_info(data: bytes) -> tuple[int, int, int]:
    width = height = 0
    orientation = 1
    position = 2
    while position + 4 <= len(data):
        if data[position] != 0xFF:
            position += 1
            continue
        marker = data[position + 1]
        if marker == 0xDA:
            break
        if marker == 0xD9 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
            position += 2
            continue
        segment_length = int.from_bytes(data[position + 2 : position + 4], "big")
        if segment_length < 2 or position + 2 + segment_length > len(data):
            break
        payload_start = position + 4
        payload_end = position + 2 + segment_length
        payload = data[payload_start:payload_end]
        if marker == 0xE1 and payload.startswith(b"Exif\x00\x00"):
            orientation = _tiff_orientation(payload[6:])
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC) and len(payload) >= 5:
            height = int.from_bytes(payload[1:3], "big")
            width = int.from_bytes(payload[3:5], "big")
        position += 2 + segment_length
    return width, height, orientation


def _png_info(data: bytes) -> tuple[int, int, int]:
    if len(data) < 24 or data[12:16] != b"IHDR":
        return 0, 0, 1
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    orientation = 1
    position = 8
    while position + 12 <= len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        kind = data[position + 4 : position + 8]
        end = position + 8 + length
        if end + 4 > len(data):
            break
        if kind == b"eXIf":
            orientation = _tiff_orientation(data[position + 8 : end])
        position = end + 4
    return width, height, orientation


def _image_info(data: bytes) -> tuple[str, int, int, int]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        fmt = "png"
        width, height, orientation = _png_info(data)
    elif data.startswith(b"\xff\xd8\xff"):
        fmt = "jpeg"
        width, height, orientation = _jpeg_info(data)
    else:
        raise UnsupportedMediaFormat("不支持的图片格式；当前只接受 PNG/JPEG")
    if width <= 0 or height <= 0:
        raise UnsupportedMediaFormat("图片头中无法读取有效宽高，拒绝猜测尺寸")
    return fmt, width, height, orientation


def _map_box_to_original(
    box: tuple[int, int, int, int],
    *,
    original_width: int,
    original_height: int,
    processed_width: int,
    processed_height: int,
    orientation: int,
) -> CoordinateBox:
    """把 OCR 的处理后坐标映射回原始图片像素坐标（含 EXIF 旋转/镜像逆变换）。"""
    x, y, width, height = box
    swapped = orientation in (5, 6, 7, 8)
    upright_width = original_height if swapped else original_width
    upright_height = original_width if swapped else original_height
    scale_x = upright_width / processed_width
    scale_y = upright_height / processed_height
    x_u, y_u = x * scale_x, y * scale_y
    w_u, h_u = width * scale_x, height * scale_y

    if orientation == 2:
        x_o, y_o, w_o, h_o = original_width - (x_u + w_u), y_u, w_u, h_u
    elif orientation == 3:
        x_o, y_o, w_o, h_o = (
            original_width - (x_u + w_u),
            original_height - (y_u + h_u),
            w_u,
            h_u,
        )
    elif orientation == 4:
        x_o, y_o, w_o, h_o = x_u, original_height - (y_u + h_u), w_u, h_u
    elif orientation == 5:
        x_o, y_o, w_o, h_o = y_u, x_u, h_u, w_u
    elif orientation == 6:
        x_o, y_o, w_o, h_o = y_u, original_height - (x_u + w_u), h_u, w_u
    elif orientation == 7:
        x_o, y_o, w_o, h_o = (
            original_width - (y_u + h_u),
            original_height - (x_u + w_u),
            h_u,
            w_u,
        )
    elif orientation == 8:
        x_o, y_o, w_o, h_o = original_width - (y_u + h_u), x_u, h_u, w_u
    else:
        x_o, y_o, w_o, h_o = x_u, y_u, w_u, h_u

    left = max(0, min(original_width, int(round(x_o))))
    top = max(0, min(original_height, int(round(y_o))))
    right = max(left, min(original_width, int(round(x_o + w_o))))
    bottom = max(top, min(original_height, int(round(y_o + h_o))))
    return CoordinateBox(x=left, y=top, w=right - left, h=bottom - top)


def _ffmpeg_image(
    data: bytes,
    fmt: str,
    ffmpeg: str | None,
) -> tuple[bytes, int, int]:
    executable = _require_ffmpeg(ffmpeg, "图片需要 EXIF 纠正或缩放/压缩")
    suffix = ".png" if fmt == "png" else ".jpg"
    with tempfile.TemporaryDirectory(prefix="tol-media-image-") as directory:
        input_path = Path(directory) / f"source{suffix}"
        output_path = Path(directory) / f"processed{suffix}"
        input_path.write_bytes(data)
        _source_format, source_width, source_height, _source_orientation = _image_info(data)
        source_long_side = max(source_width, source_height)
        side_limits = tuple(
            sorted(
                {
                    max(1, min(MAX_IMAGE_SIDE, round(source_long_side * factor)))
                    for factor in (1.0, 0.9, 0.8, 0.7, 0.6, 0.5)
                },
                reverse=True,
            )
        )
        qualities = (3, 5, 7, 9, 11) if fmt == "jpeg" else (None,)
        for side in side_limits:
            for quality in qualities:
                output_path.unlink(missing_ok=True)
                scale = (
                    f"scale=w='min({side},iw)':h='min({side},ih)':"
                    "force_original_aspect_ratio=decrease"
                )
                command = [
                    executable,
                    "-hide_banner",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(input_path),
                    "-frames:v",
                    "1",
                    "-vf",
                    scale,
                    "-map_metadata",
                    "-1",
                ]
                if fmt == "jpeg":
                    command.extend(["-q:v", str(quality)])
                else:
                    command.extend(["-compression_level", "9"])
                command.append(str(output_path))
                _run_ffmpeg(command)
                try:
                    output = output_path.read_bytes()
                except OSError as exc:
                    raise MediaProcessingError(f"FFmpeg 未生成图片输出：{exc}") from exc
                if len(output) <= MAX_IMAGE_BYTES:
                    _out_fmt, width, height, _orientation = _image_info(output)
                    if width <= MAX_IMAGE_SIDE and height <= MAX_IMAGE_SIDE:
                        return output, width, height
        raise MediaTooLarge(
            f"图片已尝试缩放压缩，输出仍超过 {MAX_IMAGE_BYTES // (1024 * 1024)}MB；"
            "请先裁剪无关区域后重试。"
        )


def _sensitive_kind(text: str) -> str | None:
    digits = re.sub(r"\D", "", text)
    if _PHONE_RE.search(digits):
        return "phone"
    if _BANK_CARD_RE.search(digits):
        return "bank_card"
    return None


def preprocess_image(
    source: bytes | bytearray | str | Path,
    *,
    ffmpeg: str | None = None,
) -> ProcessedImage:
    """纠正 EXIF、处理超大图片，并复用 T-03 OCR 坐标定位敏感号码。

    输入图片允许在单次请求上限内（12MB）进入预处理；输出遵守 T-17 的 4MB/4000px
    识别门槛。上传 API 当前仍有 4MB 读时限制，本函数不会修改或绕过该接口限制。
    """
    data, _name = _read_source(source, MAX_REQUEST_BYTES, "图片")
    fmt, original_width, original_height, orientation = _image_info(data)
    needs_transform = (
        len(data) > MAX_IMAGE_BYTES
        or original_width > MAX_IMAGE_SIDE
        or original_height > MAX_IMAGE_SIDE
        or orientation != 1
    )
    transforms: list[str] = []
    if needs_transform:
        output, width, height = _ffmpeg_image(data, fmt, ffmpeg)
        transforms.append("ffmpeg_auto_orientation_and_scale")
    else:
        output, width, height = data, original_width, original_height

    if len(output) > MAX_IMAGE_BYTES or width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE:
        raise MediaTooLarge("处理后的图片仍不符合 T-03 OCR 门槛（4MB / 4000px）")

    ocr_result = vision_ocr.extract_text(output)
    warnings: list[str] = []
    if ocr_result.backend == "not-implemented":
        warnings.append("ocr_not_configured_sensitive_regions_unavailable")
    elif not ocr_result.blocks:
        warnings.append("ocr_returned_no_text_blocks")

    sensitive_regions: list[SensitiveRegion] = []
    text_boxes: list[CoordinateBox] = []
    for index, block in enumerate(ocr_result.blocks):
        mapped = _map_box_to_original(
            (block.x, block.y, block.w, block.h),
            original_width=original_width,
            original_height=original_height,
            processed_width=width,
            processed_height=height,
            orientation=orientation,
        )
        if mapped.w > 0 and mapped.h > 0:
            text_boxes.append(mapped)
        kind = _sensitive_kind(block.text)
        if kind:
            sensitive_regions.append(
                SensitiveRegion(
                    kind=kind,
                    box=mapped,
                    masked_text=mask_sensitive(normalize(block.text)),
                    source_block_index=index,
                )
            )

    chat_region = None
    if text_boxes:
        warnings.append("chat_region_is_union_of_ocr_text_bounds_not_semantic_detection")
        left = min(box.x for box in text_boxes)
        top = min(box.y for box in text_boxes)
        right = max(box.x + box.w for box in text_boxes)
        bottom = max(box.y + box.h for box in text_boxes)
        chat_region = CoordinateBox(left, top, right - left, bottom - top)

    if orientation != 1:
        transforms.append(f"exif_orientation_{orientation}_corrected")
    if len(output) != len(data):
        transforms.append("image_size_optimized")
    metadata = AuditMetadata(
        sha256=_sha256(data),
        source_format=fmt,
        output_format=fmt,
        input_bytes=len(data),
        output_bytes=len(output),
        warnings=tuple(warnings),
        transforms=tuple(dict.fromkeys(transforms)),
    )
    return ProcessedImage(
        image_bytes=output,
        metadata=metadata,
        original_width=original_width,
        original_height=original_height,
        width=width,
        height=height,
        exif_orientation=orientation,
        orientation_corrected=orientation != 1,
        chat_region=chat_region,
        sensitive_regions=tuple(sensitive_regions),
        ocr_backend=ocr_result.backend,
    )


def prep(
    source: str | Path | bytes | bytearray,
    *,
    modality: str | None = None,
    ffmpeg: str | None = None,
) -> ProcessedText | ProcessedAudio | ProcessedImage:
    """统一入口。可显式传 modality，也可按文件魔数自动识别。"""
    if modality == "text":
        if not isinstance(source, str):
            raise TypeError("文本模式需要 str 输入")
        return preprocess_text(source)
    if modality == "audio":
        return preprocess_audio(source, ffmpeg=ffmpeg)
    if modality == "image":
        return preprocess_image(source, ffmpeg=ffmpeg)
    if modality is not None:
        raise ValueError("modality 只接受 text / audio / image")

    if isinstance(source, str) and not Path(source).is_file():
        return preprocess_text(source)
    if isinstance(source, (str, Path)):
        path = Path(source)
        try:
            with path.open("rb") as stream:
                header = stream.read(16)
        except OSError as exc:
            raise MediaProcessingError(f"无法读取输入文件 {path}: {exc}") from exc
    else:
        header = bytes(source[:16])

    if header.startswith((b"RIFF", b"#!AMR\n", b"#!AMR-WB\n", b"ID3", b"OggS", b"fLaC")) or (
        len(header) >= 8 and header[4:8] == b"ftyp"
    ) or (len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0):
        return preprocess_audio(source, ffmpeg=ffmpeg)
    if header.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
        return preprocess_image(source, ffmpeg=ffmpeg)
    if isinstance(source, (bytes, bytearray)):
        try:
            return preprocess_text(bytes(source).decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise UnsupportedMediaFormat("无法识别输入：既不是支持的音视频，也不是 UTF-8 文本") from exc
    try:
        return preprocess_text(Path(source).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise UnsupportedMediaFormat("无法识别输入：既不是支持的音视频，也不是 UTF-8 文本") from exc
