# Audio Loudness Tool

本地运行的音频分贝检测与批量音量统一工具。

## 在线使用

打开 GitHub Pages 后，可以在浏览器里：

- 拖拽音频文件检测 dBFS / 近似 LUFS
- 用校准音频估算 dB SPL
- 批量拖拽音频并按目标响度统一
- 用参考音频作为统一标准

浏览器版所有处理都在本机完成，不上传音频。浏览器批量导出会输出 WAV。

## 批处理脚本

如果需要保留 MP3 / FLAC / OGG 等原格式，使用本地脚本：

```bash
python3 normalize_audio_batch.py --mode lufs --target-lufs -16 --peak-limit -1 --limiter -o normalized_audio 音频文件夹
```

也可以使用参考音频作为标准：

```bash
python3 normalize_audio_batch.py --mode lufs --match-to 参考音频.wav --peak-limit -1 --limiter -o normalized_audio 音频文件夹
```

本地脚本处理非 WAV 格式需要安装 `ffmpeg`。
