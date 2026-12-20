"""项目入口。

用法：
    python main.py check
    python main.py init
    python main.py run
    python main.py status
    python main.py report --latest
    python main.py test
"""
import sys

from ttauto.cli import main

if __name__ == "__main__":
    sys.exit(main())
