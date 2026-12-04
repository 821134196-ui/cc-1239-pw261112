#!/usr/bin/env python3
"""脚本式入口：python run_drill.py compare [--out results]

等价于 ``python3 -m probe_drill``，方便直接以脚本路径调用。
仅使用 Python 标准库（Python >= 3.10）。
"""
import sys

from probe_drill.cli import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
