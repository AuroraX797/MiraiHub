#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""千问办公邀请领会员 —— 网关目录轻量入口（逻辑与素材均在 admin/platform/qwenwork/ 网关目录内）。

直接运行：
  python admin/platform/qwenwork/scripts/qwenwork-referral.py --token "eyJ..."
  python admin/platform/qwenwork/scripts/qwenwork-referral.py --login --count 3
  python admin/platform/qwenwork/scripts/qwenwork-referral.py --preview 3
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from admin.platform.qwenwork.services.referral import main

if __name__ == "__main__":
    main()
