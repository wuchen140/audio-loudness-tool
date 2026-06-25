#!/bin/zsh
cd "$(dirname "$0")"

echo "把音频文件或文件夹拖到这个窗口，然后按回车："
read input_paths

if [ -z "$input_paths" ]; then
  echo "没有输入文件或文件夹。"
  read -k 1 "?按任意键退出..."
  exit 1
fi

echo ""
echo "选择统一标准："
echo "1) 固定目标响度 LUFS（默认 -16.0，按 upweapon_louder_4dB 标准）"
echo "2) 跟随一个参考音频的大小"
echo "输入 1 或 2，然后回车："
read mode_choice

match_arg=""
target_arg="--mode lufs --target-lufs -16.0"
if [ "$mode_choice" = "2" ]; then
  echo "把参考音频文件拖到这个窗口，然后按回车："
  read reference_file
  if [ -z "$reference_file" ]; then
    echo "没有输入参考音频。"
    read -k 1 "?按任意键退出..."
    exit 1
  fi
  target_arg=""
  match_arg="--mode lufs --match-to $reference_file"
else
  echo "目标 LUFS，直接回车使用 -16.0："
  read target_lufs
  if [ -z "$target_lufs" ]; then
    target_lufs="-16.0"
  fi
  target_arg="--mode lufs --target-lufs '$target_lufs'"
fi

echo ""
echo "是否开启限幅器？短音效建议开启，直接回车默认开启。"
echo "输入 n 关闭，直接回车开启："
read limiter_choice
limiter_arg="--limiter"
if [ "$limiter_choice" = "n" ] || [ "$limiter_choice" = "N" ]; then
  limiter_arg=""
fi

echo ""
echo "输出目录，直接回车使用 normalized_audio："
read output_dir
if [ -z "$output_dir" ]; then
  output_dir="normalized_audio"
fi

echo ""
echo "开始处理..."
eval "python3 normalize_audio_batch.py $target_arg $match_arg $limiter_arg -o '$output_dir' $input_paths"

echo ""
read -k 1 "?处理结束，按任意键退出..."
