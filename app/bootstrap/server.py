import os
import sys

import uvicorn
from uvicorn.supervisors import Multiprocess


def serve_application(app, host: str, port: int) -> None:
    previous_root = os.environ.get("DOCUMENTCHECK_ROOT_DIR")
    os.environ["DOCUMENTCHECK_ROOT_DIR"] = str(app.config["ROOT_DIR"])
    try:
        factory = "app.bootstrap.asgi:create_asgi_app"
        options = dict(
            factory=True,
            host=host,
            port=port,
            workers=app.config["WEB_WORKERS"],
            interface="asgi3",
            loop="asyncio",
            http="h11",
            ws="none",
            lifespan="off",
            access_log=False,
            # 各进程的应用工厂统一初始化日志，保留文件与控制台各自的输出策略。
            log_config=None,
            # 代理信任与身份策略统一由应用层配置处理。
            proxy_headers=False,
        )
        if sys.platform == "win32" and options["workers"] > 1:
            # Windows 共享句柄在父进程先进入监听状态，子进程仅接管已就绪的套接字。
            config = uvicorn.Config(factory, **options)
            with config.bind_socket() as sock:
                sock.listen(config.backlog)
                Multiprocess(config, sockets=[sock]).run()
        else:
            uvicorn.run(factory, **options)
    finally:
        if previous_root is None:
            os.environ.pop("DOCUMENTCHECK_ROOT_DIR", None)
        else:
            os.environ["DOCUMENTCHECK_ROOT_DIR"] = previous_root
