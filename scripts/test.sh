#!/usr/bin/env bash
# 全量测试，4 个进程并行（约 2 分钟；串行要 5 分钟）。
#   scripts/test.sh                 全部
#   scripts/test.sh app/pages       只跑一部分（参数原样交给 pytest）
# 只跑一两个文件时直接 `pytest 文件` 更快——起并行进程本身要几秒。
# 想看哪些测试慢：scripts/test.sh --durations=20
set -euo pipefail
cd "$(dirname "$0")/.."
exec .venv/bin/python -m pytest -q -p no:cacheprovider -n "${TEST_WORKERS:-4}" --dist loadgroup "$@"
