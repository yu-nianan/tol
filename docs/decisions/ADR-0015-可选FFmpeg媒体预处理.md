---
title: ADR-0015 可选 FFmpeg 媒体预处理
owner: C
status: review
last_updated: 2026-12-06
related_code: app/pipelines/media
summary: FFmpeg 作为可选外部工具负责非标准音频转码和图片 EXIF 纠正/缩放；不新增 Python 依赖，不改变上传上限或既有识别契约
audience: both
depends_on: [../INDEX.md, ADR-0009-上传体积与类型的三层防护.md]
---

# ADR-0015 可选 FFmpeg 媒体预处理

- 状态：提议，待队长审核
- 影响范围：`app/pipelines/media/**`、`tests/media/**`
- 不影响：`app/core/limits.py`、`app/schemas/**`、上传路由、ASR/OCR 实现

## 1. 背景

T-13 需要把常见音频统一为 16kHz、16bit、单声道 WAV，并处理手机图片的 EXIF 方向和尺寸门槛。仓库不允许自行增加 Python 依赖；同时 T-17 / ADR-0009 已冻结上传体积和类型检查，不能在媒体预处理里另设一套上限。

## 2. 决策

1. FFmpeg 是可选外部可执行程序，不写入 Python 依赖清单。
2. 已符合标准的 PCM WAV 使用 Python 标准库处理；M4A、AMR、MP3、OGG、FLAC，以及需解码/重编码的 WAV，只有检测到 FFmpeg 时才转码。
3. 音频输出统一为 PCM 16bit、16kHz、单声道，并做峰值归一化；超过 180 秒明确报错，不静默截断。
4. PNG/JPEG 在需要纠正 EXIF 或缩放压缩时使用 FFmpeg；输出继续遵守 T-03 的 4MB / 4000px 识别门槛。
5. OCR 继续复用 T-03 的现有入口。OCR 未配置时返回警告，不伪造文本或敏感区域。
6. 处理结果记录输入 SHA-256、输入/输出大小、格式、转换步骤和 warnings；原始文件不写入仓库，外部工具临时文件使用自动清理目录。
7. 静音切段不在本次实现：ADR-0009 已将切分留待真实 ASR/VAD 能力就绪后处理；T-25 尚未交付前，结果明确标记 segmentation deferred。

## 3. 代价与限制

- 未安装 FFmpeg 时，非标准音频及需要方向纠正/缩放的图片会明确报错并给出安装或手动转换提示。
- 当前上传 API 的图片读取上限仍是 4MB；本模块接收不超过 12MB 的图片字节以便离线/内部预处理，但不会改变 API 限制，也不能绕过 T-17。
- 当前“聊天区域”是 OCR 文本框的外接矩形，不是语义级聊天气泡检测；结果会附 warning。
- 手机号/银行卡位置依赖现有 OCR 文本块，OCR 未启用或无文本时不能定位。
- 线性插值重采样满足当前统一采样率需求，不承诺专业音频保真。

## 4. 推翻条件

- 项目统一改用其他受支持的媒体解码器；
- 需要支持超过 180 秒的整通录音，且已定义分段、时间戳和存储契约；
- 上传策略或图片格式门槛由队长通过新的 ADR 正式调整。
