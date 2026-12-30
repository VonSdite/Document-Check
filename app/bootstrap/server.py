import asyncio
import logging
import multiprocessing
import os
import select
import signal
import socket
import sys
import threading
import time
from pathlib import Path

import portalocker
import uvicorn
from uvicorn.supervisors import Multiprocess

logger = logging.getLogger(__name__)
WEB_EXIT_GRACE_SECONDS = 15


class _SharedListener(socket.socket):
    """仅串行化共享监听队列的检查与取出，不在事件循环中等待锁。"""

    _gate = None

    def listen(self, backlog=socket.SOMAXCONN):
        if not self.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            super().listen(backlog)
        if self._gate is None:
            path = (
                Path(os.environ["DOCUMENTCHECK_ROOT_DIR"])
                / "instance"
                / "web-accept.lock"
            )
            self._gate = path.open("a+b", buffering=0)

    def accept(self):
        try:
            portalocker.lock(self._gate, portalocker.LOCK_EX | portalocker.LOCK_NB)
        except portalocker.exceptions.AlreadyLocked:
            raise BlockingIOError from None
        try:
            # 其他 worker 可能已经取走触发可读通知的连接。
            if not select.select([self], [], [], 0)[0]:
                raise BlockingIOError
            self.setblocking(False)
            return super().accept()
        finally:
            portalocker.unlock(self._gate)

    def close(self):
        if self._gate is not None:
            self._gate.close()
            self._gate = None
        super().close()


class WindowsWorkerLoop(asyncio.SelectorEventLoop):
    """只为当前工作进程接管由父进程传入的监听套接字。"""

    async def create_server(self, *args, sock=None, **kwargs):
        if sock is None:
            return await super().create_server(*args, **kwargs)
        listener = _SharedListener(
            sock.family, sock.type, sock.proto, fileno=sock.detach()
        )
        try:
            return await super().create_server(*args, sock=listener, **kwargs)
        except BaseException:
            listener.close()
            raise


class WindowsWorkers(Multiprocess):
    """共享关停期限，优先等待正常退出，超时只终止本服务仍存活的 Web 子进程。"""

    def join_all(self):
        deadline = time.monotonic() + WEB_EXIT_GRACE_SECONDS
        for worker in self.processes:
            worker.process.join(timeout=max(0, deadline - time.monotonic()))
            if worker.exitcode is None:
                logger.warning("Web 子进程关停超时，准备终止 pid=%s", worker.pid)
                worker.kill()
                worker.process.join(timeout=2)


def _watch_web_parent(parent, loop):
    """等待启动本 worker 的进程句柄，父进程异常退出时收回当前进程。"""
    parent.join()
    try:
        loop.call_soon_threadsafe(signal.raise_signal, signal.SIGTERM)
    except RuntimeError:
        # 事件循环已关闭，仍有阻塞线程时沿用相同的退出期限。
        pass
    time.sleep(WEB_EXIT_GRACE_SECONDS)
    os._exit(1)


def create_worker_app():
    """在多进程服务中先监测父进程，再装配应用。"""
    from app.bootstrap.asgi import create_asgi_app

    parent = multiprocessing.parent_process()
    if parent is not None:
        threading.Thread(
            target=_watch_web_parent,
            args=(parent, asyncio.get_running_loop()),
            name="web-parent",
            daemon=True,
        ).start()
    return create_asgi_app()


def serve_application(app, host: str, port: int) -> None:
    previous_root = os.environ.get("DOCUMENTCHECK_ROOT_DIR")
    os.environ["DOCUMENTCHECK_ROOT_DIR"] = str(app.config["ROOT_DIR"])
    try:
        factory = (
            "app.bootstrap.server:create_worker_app"
            if app.config["WEB_WORKERS"] > 1
            else "app.bootstrap.asgi:create_asgi_app"
        )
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
            timeout_graceful_shutdown=10,
            access_log=False,
            # 各进程的应用工厂统一初始化日志，保留文件与控制台各自的输出策略。
            log_config=None,
            # 代理信任与身份策略统一由应用层配置处理。
            proxy_headers=False,
        )
        if sys.platform == "win32" and options["workers"] > 1:
            # Windows 共享句柄在父进程先进入监听状态，子进程仅接管已就绪的套接字。
            options["loop"] = "app.bootstrap.server:WindowsWorkerLoop"
            config = uvicorn.Config(factory, **options)
            with config.bind_socket() as sock:
                sock.setblocking(False)
                sock.listen(config.backlog)
                WindowsWorkers(config, sockets=[sock]).run()
        else:
            uvicorn.run(factory, **options)
    finally:
        if previous_root is None:
            os.environ.pop("DOCUMENTCHECK_ROOT_DIR", None)
        else:
            os.environ["DOCUMENTCHECK_ROOT_DIR"] = previous_root
