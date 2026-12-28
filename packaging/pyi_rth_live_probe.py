"""在 PyInstaller 第三方运行时钩子加载 NLTK 和科学计算依赖前分派连接检测。"""

import sys

if sys.argv[1:] == ["--live-db-probe"]:
    from core.live_db.probe_worker import worker_main

    raise SystemExit(worker_main())
