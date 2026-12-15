"""轻量 .env 加载器，避免额外依赖 python-dotenv。

在读取任何环境变量（包括 import 其它模块）之前调用 load_dotenv()，
即可让 .env 中的配置生效。已存在的环境变量不会被覆盖。
"""
import os


def load_dotenv(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception:
        pass
