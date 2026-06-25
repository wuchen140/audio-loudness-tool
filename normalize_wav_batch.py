#!/usr/bin/env python3
"""Batch-normalize common audio files to a shared loudness."""

from __future__ import annotations

import argparse
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import wave
from dataclasses import dataclass
from pathlib import Path


SUPPORTED_WIDTHS = {1, 2, 3, 4}
AUDIO_EXTENSIONS = {
    ".aac",
    ".aif",
    ".aiff",
    ".flac",
    ".m4a",
    ".mp3",
    ".oga",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
}


@dataclass
class AudioStats:
    rms_dbfs: float | None
    peak_dbfs: float | None
    rms_linear: float
    peak_linear: float
    lufs: float | None = None
    true_peak_dbfs: float | None = None


@dataclass
class ProcessResult:
    source: Path
    output: Path | None
    level_before: float | None
    peak_before: float | None
    gain_db: float
    level_after: float | None
    peak_after: float | None
    clipped_by_peak_limit: bool
    skipped_reason: str | None = None


def dbfs(value: float) -> float | None:
    if value <= 0:
        return None
    return 20.0 * math.log10(value)


def db_to_linear(db_value: float) -> float:
    return 10.0 ** (db_value / 20.0)


def format_db(value: float | None) -> str:
    if value is None:
        return "-inf"
    return f"{value:.2f}"


def sample_iter(raw: bytes, sample_width: int):
    if sample_width == 1:
        for byte in raw:
            yield (byte - 128) / 128.0
        return

    if sample_width == 2:
        count = len(raw) // 2
        for (sample,) in struct.iter_unpack("<h", raw[: count * 2]):
            yield sample / 32768.0
        return

    if sample_width == 3:
        for index in range(0, len(raw) - 2, 3):
            sample = int.from_bytes(raw[index : index + 3], "little", signed=False)
            if sample & 0x800000:
                sample -= 0x1000000
            yield sample / 8388608.0
        return

    if sample_width == 4:
        count = len(raw) // 4
        for (sample,) in struct.iter_unpack("<i", raw[: count * 4]):
            yield sample / 2147483648.0
        return

    raise ValueError(f"Unsupported WAV sample width: {sample_width} bytes")


def encode_sample(sample: float, sample_width: int) -> bytes:
    sample = max(-1.0, min(1.0, sample))
    if sample_width == 1:
        value = int(round(sample * 127.0 + 128.0))
        return bytes((max(0, min(255, value)),))

    if sample_width == 2:
        value = int(round(sample * 32767.0))
        return struct.pack("<h", max(-32768, min(32767, value)))

    if sample_width == 3:
        value = int(round(sample * 8388607.0))
        value = max(-8388608, min(8388607, value))
        if value < 0:
            value += 0x1000000
        return value.to_bytes(3, "little", signed=False)

    if sample_width == 4:
        value = int(round(sample * 2147483647.0))
        return struct.pack("<i", max(-2147483648, min(2147483647, value)))

    raise ValueError(f"Unsupported WAV sample width: {sample_width} bytes")


def analyze_raw(raw: bytes, sample_width: int) -> AudioStats:
    sample_count = 0
    sum_squares = 0.0
    peak = 0.0

    for sample in sample_iter(raw, sample_width):
        amplitude = abs(sample)
        if amplitude > peak:
            peak = amplitude
        sum_squares += sample * sample
        sample_count += 1

    if sample_count == 0:
        return AudioStats(None, None, 0.0, 0.0)

    rms = math.sqrt(sum_squares / sample_count)
    return AudioStats(dbfs(rms), dbfs(peak), rms, peak)


def normalize_raw(raw: bytes, sample_width: int, gain_db: float) -> bytes:
    gain = db_to_linear(gain_db)
    chunks = bytearray()
    for sample in sample_iter(raw, sample_width):
        chunks.extend(encode_sample(sample * gain, sample_width))
    return bytes(chunks)


def read_wav(path: Path) -> tuple[wave._wave_params, bytes]:
    with wave.open(str(path), "rb") as wav_file:
        params = wav_file.getparams()
        if params.sampwidth not in SUPPORTED_WIDTHS:
            raise ValueError(f"unsupported sample width: {params.sampwidth} bytes")
        if params.comptype != "NONE":
            raise ValueError(f"compressed WAV is not supported: {params.comptype}")
        raw = wav_file.readframes(params.nframes)
    return params, raw


def write_wav(path: Path, params: wave._wave_params, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setparams(params)
        wav_file.writeframes(raw)


def ffmpeg_path() -> str | None:
    return shutil.which("ffmpeg")


def run_ffmpeg(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def analyze_audio_ffmpeg(path: Path) -> AudioStats:
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")

    completed = run_ffmpeg(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ]
    )
    output = completed.stderr + completed.stdout
    if completed.returncode != 0:
        raise ValueError(output.strip() or "ffmpeg failed to read file")

    mean_match = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", output)
    max_match = re.search(r"max_volume:\s*([-\d.]+)\s*dB", output)
    if not mean_match or not max_match:
        raise ValueError("ffmpeg did not return volume statistics")

    rms_dbfs = float(mean_match.group(1))
    peak_dbfs = float(max_match.group(1))
    lufs, true_peak = analyze_lufs_ffmpeg(path)
    return AudioStats(
        rms_dbfs,
        peak_dbfs,
        db_to_linear(rms_dbfs),
        db_to_linear(peak_dbfs),
        lufs,
        true_peak,
    )


def analyze_lufs_ffmpeg(path: Path) -> tuple[float | None, float | None]:
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        return None, None

    completed = run_ffmpeg(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-filter_complex",
            "ebur128=peak=true",
            "-f",
            "null",
            "-",
        ]
    )
    output = completed.stderr + completed.stdout
    if completed.returncode != 0:
        return None, None

    lufs_matches = re.findall(r"\bI:\s*([-\d.]+)\s*LUFS", output)
    peak_matches = re.findall(r"\bPeak:\s*([-\d.]+)\s*dBFS", output)
    lufs = float(lufs_matches[-1]) if lufs_matches else None
    true_peak = float(peak_matches[-1]) if peak_matches else None
    if lufs is not None and lufs <= -69.9:
        lufs = None
    return lufs, true_peak


def normalize_audio_ffmpeg(
    source: Path,
    output_path: Path,
    gain_db: float,
    limiter: bool,
    peak_limit_dbfs: float,
) -> None:
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    filters = [f"volume={gain_db:.6f}dB"]
    if limiter:
        limit = db_to_linear(peak_limit_dbfs)
        filters.append(f"alimiter=limit={limit:.6f}:level=false")

    completed = run_ffmpeg(
        [
            ffmpeg,
            "-hide_banner",
            "-y",
            "-i",
            str(source),
            "-map_metadata",
            "0",
            "-af",
            ",".join(filters),
            str(output_path),
        ]
    )
    if completed.returncode != 0:
        raise ValueError((completed.stderr + completed.stdout).strip() or "ffmpeg failed")


def analyze_audio(path: Path) -> AudioStats:
    if ffmpeg_path():
        return analyze_audio_ffmpeg(path)

    if path.suffix.lower() != ".wav":
        raise ValueError("处理非 WAV 格式需要安装 ffmpeg")

    params, raw = read_wav(path)
    return analyze_raw(raw, params.sampwidth)


def normalize_audio(
    source: Path,
    output_path: Path,
    gain_db: float,
    limiter: bool,
    peak_limit_dbfs: float,
) -> None:
    if ffmpeg_path():
        normalize_audio_ffmpeg(source, output_path, gain_db, limiter, peak_limit_dbfs)
        return

    if limiter:
        raise ValueError("limiter mode requires ffmpeg")

    if source.suffix.lower() != ".wav":
        raise ValueError("处理非 WAV 格式需要安装 ffmpeg")

    params, raw = read_wav(source)
    normalized = normalize_raw(raw, params.sampwidth, gain_db)
    write_wav(output_path, params, normalized)


def output_path_for(source: Path, input_roots: list[Path], output_dir: Path) -> Path:
    for root in input_roots:
        try:
            relative = source.relative_to(root)
            return output_dir / relative
        except ValueError:
            continue
    return output_dir / source.name


def collect_audio_files(inputs: list[Path], recursive: bool) -> list[Path]:
    files: list[Path] = []
    for input_path in inputs:
        path = input_path.expanduser()
        if path.is_dir():
            pattern = "**/*" if recursive else "*"
            files.extend(
                sorted(
                    child
                    for child in path.glob(pattern)
                    if child.is_file() and child.suffix.lower() in AUDIO_EXTENSIONS
                )
            )
        elif path.is_file() and path.suffix.lower() in AUDIO_EXTENSIONS:
            files.append(path)
    return sorted(dict.fromkeys(path.resolve() for path in files))


def process_file(
    source: Path,
    output_path: Path,
    target_level_db: float,
    peak_limit_dbfs: float,
    mode: str,
    limiter: bool,
    dry_run: bool,
) -> ProcessResult:
    try:
        before = analyze_audio(source)
    except (wave.Error, EOFError, ValueError, RuntimeError, OSError) as exc:
        return ProcessResult(source, None, None, None, 0.0, None, None, False, str(exc))

    before_level = before.lufs if mode == "lufs" else before.rms_dbfs
    before_peak = before.true_peak_dbfs if mode == "lufs" else before.peak_dbfs
    if before_level is None:
        return ProcessResult(
            source,
            None,
            before_level,
            before_peak,
            0.0,
            None,
            None,
            False,
            "silent or too short for loudness measurement",
        )

    wanted_gain = target_level_db - before_level
    peak_safe_gain = peak_limit_dbfs - before_peak if before_peak is not None else wanted_gain
    applied_gain = wanted_gain if limiter else min(wanted_gain, peak_safe_gain)
    clipped_by_peak_limit = applied_gain < wanted_gain - 0.0001

    if dry_run:
        after_level = before_level + applied_gain if before_level is not None else None
        after_peak = before_peak + applied_gain if before_peak is not None else None
        return ProcessResult(
            source,
            output_path,
            before_level,
            before_peak,
            applied_gain,
            after_level,
            after_peak,
            False if limiter else clipped_by_peak_limit,
        )

    try:
        normalize_audio(source, output_path, applied_gain, limiter, peak_limit_dbfs)
        after = analyze_audio(output_path)
    except (wave.Error, EOFError, ValueError, RuntimeError, OSError) as exc:
        return ProcessResult(
            source,
            None,
            before_level,
            before_peak,
            applied_gain,
            None,
            None,
            clipped_by_peak_limit,
            str(exc),
        )

    after_level = after.lufs if mode == "lufs" else after.rms_dbfs
    after_peak = after.true_peak_dbfs if mode == "lufs" else after.peak_dbfs
    return ProcessResult(
        source,
        output_path,
        before_level,
        before_peak,
        applied_gain,
        after_level,
        after_peak,
        False if limiter else clipped_by_peak_limit,
    )


def print_results(results: list[ProcessResult], mode: str) -> None:
    level_name = "lufs" if mode == "lufs" else "rms"
    peak_name = "true_peak" if mode == "lufs" else "peak"
    print(f"file\t{level_name}_before\t{peak_name}_before\tgain\t{level_name}_after\t{peak_name}_after\tstatus")
    for result in results:
        if result.skipped_reason:
            print(
                f"{result.source}\t-\t-\t-\t-\t-\tskipped: {result.skipped_reason}"
            )
            continue
        status = "peak-limited" if result.clipped_by_peak_limit else "ok"
        print(
            f"{result.source}\t"
            f"{format_db(result.level_before)}\t"
            f"{format_db(result.peak_before)}\t"
            f"{result.gain_db:.2f}\t"
            f"{format_db(result.level_after)}\t"
            f"{format_db(result.peak_after)}\t"
            f"{status}"
        )


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Batch-normalize common audio files to a similar loudness."
    )
    parser.add_argument("inputs", nargs="+", help="Audio files or folders containing audio files")
    parser.add_argument(
        "-o",
        "--output-dir",
        default="normalized_audio",
        help="Output folder. Original files are never overwritten.",
    )
    parser.add_argument(
        "--mode",
        choices=["lufs", "rms"],
        default="lufs",
        help="Loudness standard. LUFS is closer to perceived loudness and is the default.",
    )
    parser.add_argument(
        "--target-lufs",
        type=float,
        default=-16.0,
        help="Target integrated loudness in LUFS when --mode lufs. Default: -16.0",
    )
    parser.add_argument(
        "--target-rms",
        type=float,
        default=-18.0,
        help="Target RMS loudness in dBFS when --mode rms. Default: -18.0",
    )
    parser.add_argument(
        "--match-to",
        help="Use another audio file's RMS dBFS as the target.",
    )
    parser.add_argument(
        "--peak-limit",
        type=float,
        default=-1.0,
        help="Maximum peak level in dBFS after gain. Default: -1.0",
    )
    parser.add_argument(
        "--limiter",
        action="store_true",
        help="Allow gain above the peak limit and use a limiter to catch peaks. Useful for short SFX.",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="When an input is a folder, include audio files in subfolders too.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the planned gain changes without writing files.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    input_paths = [Path(value) for value in args.inputs]
    audio_files = collect_audio_files(input_paths, args.recursive)
    if not audio_files:
        print("没有找到支持的音频文件。", file=sys.stderr)
        return 1

    target_rms = args.target_rms
    target_lufs = args.target_lufs
    if args.match_to:
        try:
            stats = analyze_audio(Path(args.match_to))
        except (wave.Error, EOFError, ValueError, RuntimeError, OSError) as exc:
            print(f"无法读取参考文件: {exc}", file=sys.stderr)
            return 1
        reference_level = stats.lufs if args.mode == "lufs" else stats.rms_dbfs
        if reference_level is None:
            print("参考文件是静音，不能作为目标音量。", file=sys.stderr)
            return 1
        if args.mode == "lufs":
            target_lufs = reference_level
        else:
            target_rms = reference_level

    if args.peak_limit > 0:
        print("峰值上限不能高于 0 dBFS。", file=sys.stderr)
        return 1

    output_dir = Path(args.output_dir).expanduser().resolve()
    input_roots = [path.expanduser().resolve() for path in input_paths if path.is_dir()]
    target_level = target_lufs if args.mode == "lufs" else target_rms
    results = [
        process_file(
            source,
            output_path_for(source, input_roots, output_dir),
            target_level,
            args.peak_limit,
            args.mode,
            args.limiter,
            args.dry_run,
        )
        for source in audio_files
    ]

    if args.mode == "lufs":
        print(f"目标响度: {target_lufs:.2f} LUFS")
    else:
        print(f"目标 RMS: {target_rms:.2f} dBFS")
    print(f"峰值上限: {args.peak_limit:.2f} dBFS")
    print(f"限幅器: {'开启' if args.limiter else '关闭'}")
    print(f"输出目录: {output_dir}")
    print_results(results, args.mode)

    skipped = sum(1 for result in results if result.skipped_reason)
    written = sum(1 for result in results if result.output and not result.skipped_reason)
    if args.dry_run:
        print(f"预览完成: {written} 个文件可处理，{skipped} 个跳过。")
    else:
        print(f"完成: 写出 {written} 个文件，跳过 {skipped} 个。")
    return 0 if skipped == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
