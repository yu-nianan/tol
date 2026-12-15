---
title: 媒体预处理模块
owner: C
status: review
last_updated: 2026-12-06
related_code: app/pipelines/media
summary: 统一文本、音频、图片输入清洗，提供哈希审计、音频规范化、图片方向尺寸处理和 OCR 坐标映射
audience: both
depends_on: [../INDEX.md, ../tickets/T-13-媒体预处理-C.md, ../decisions/ADR-0015-可选FFmpeg媒体预处理.md]
---

# 模块说明：media

## 1. 入口

- `prep(source, modality=None, ffmpeg=None)`：统一分发入口，支持按魔数识别文件或显式指定 `text / audio / image`。
- `preprocess_text(text)`：复用现有文本归一化与敏感信息脱敏。
- `preprocess_audio(source, ffmpeg=None)`：识别容器、必要时 FFmpeg 转码，输出 PCM 16bit / 16kHz / 单声道 WAV。
- `preprocess_image(source, ffmpeg=None)`：识别 PNG/JPEG，必要时 EXIF 方向纠正和缩放压缩，再调用现有 OCR。

## 2. 输出与审计

每个结果均携带 `AuditMetadata`：输入 SHA-256、源/目标格式、输入/输出字节数、warnings、transforms、是否截断、是否持久化原件。

图片结果额外包含原始/处理后尺寸、EXIF orientation、OCR 文本框外接区域、敏感号码区域和 OCR backend。敏感文本只以脱敏形式输出。

## 3. 外部工具与降级

- FFmpeg 不属于 Python 强制依赖。未安装时，必须使用 FFmpeg 的素材抛出 `FFmpegRequired`，不会假装成功。
- OCR 复用 `app.pipelines.vision.ocr.extract_text`；未配置时保留空结果并记录 warning。
- 音频超过 180 秒会抛出 `AudioDurationExceeded`，不静默截断。
- 静音切段标记为 deferred，等待 T-25 / 后续 ADR；本模块不改写 T-02 的识别契约。

## 4. 限制

- 当前上传接口仍按 T-17 限制图片 4MB；本模块不修改接口、不绕过上传层。
- 聊天区域是 OCR 文本块外接矩形，不等于语义级聊天气泡检测。
- OCR 未启用时不能定位图像中的手机号或银行卡。
- 原始素材只在内存或自动清理的临时目录中短暂存在；不要把真实素材提交到仓库。
