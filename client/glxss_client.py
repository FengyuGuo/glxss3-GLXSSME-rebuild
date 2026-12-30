#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GLXSS G25 PC 客户端入口。

用法：
    python3 client/glxss_client.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from glxss_pc.gui import main  # noqa: E402


if __name__ == "__main__":
    main()
