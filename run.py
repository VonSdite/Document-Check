import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from app.bootstrap.diagnostics import run_entrypoint
from app.infrastructure.subprocesses import PROJECT_ROOT, python_module_command

logger = logging.getLogger("app.run")


SUPERVISOR_STOP_TIMEOUT_SECONDS = 20
SUPERVISOR_START_TIMEOUT_SECONDS = 10
SUPERVISOR_MAX_BACKOFF_SECONDS = 30


def main() -> None:
    from app.bootstrap.factory import create_app
    from app.bootstrap.server import serve_application
    from app.infrastructure.network import access_urls
    from app.web.observability import log_startup_self_check

    app = create_app()
    host = os.environ.get("HOST", app.config["LISTEN_HOST"])
    port = int(os.environ.get("PORT", app.config["LISTEN_PORT"]))
    supervisor = _start_task_supervisor(app)
    stopping = threading.Event()
    monitor = threading.Thread(
        target=_monitor_task_supervisor,
        args=(app, supervisor, stopping),
        name="task-supervisor-monitor",
        daemon=True,
    )
    try:
        monitor.start()
        log_startup_self_check(app)
        logger.info(
            "服务监听：http://%s:%s pid=%s url_prefix=%s proxy_fix=%s "
            "web_server=uvicorn web_workers=%s web_threads=%s max_task_processes=%s",
            host,
            port,
            os.getpid(),
            app.config["APPLICATION_ROOT"],
            app.config["PROXY_FIX"],
            app.config["WEB_WORKERS"],
            app.config["WEB_THREADS"],
            app.config["MAX_TASK_PROCESSES"],
            extra={"console_notice": True},
        )
        for url in access_urls(host, port):
            logger.info("可访问地址：%s", url, extra={"console_notice": True})
        serve_application(app, host, port)
    finally:
        stopping.set()
        if monitor.ident is None:
            _stop_task_supervisor(supervisor)
        else:
            monitor.join(
                timeout=SUPERVISOR_START_TIMEOUT_SECONDS
                + SUPERVISOR_STOP_TIMEOUT_SECONDS
                + 5
            )
            if monitor.is_alive():
                logger.warning(
                    "任务调度监测线程关停超时，退出后由父进程控制管道通知调度器停止"
                )


def _monitor_task_supervisor(app, supervisor, stopping):
    """仅在已就绪的调度器异常退出后恢复，退避期间立即响应关停。"""
    delay = 1
    started = time.monotonic()
    try:
        while True:
            if supervisor is not None:
                if stopping.wait(0.5):
                    return
                code = supervisor.poll()
                if code is None:
                    continue
                if code == 0:
                    return
                if time.monotonic() - started >= 60:
                    delay = 1
                logger.warning(
                    "任务调度进程异常退出 pid=%s exit_code=%s", supervisor.pid, code
                )
                _stop_task_supervisor(supervisor)
                supervisor = None
            if stopping.wait(delay):
                return
            delay = min(2 * delay, SUPERVISOR_MAX_BACKOFF_SECONDS)
            try:
                supervisor = _start_task_supervisor(app)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                logger.exception("任务调度进程恢复失败，%s 秒后再次尝试", delay)
            else:
                started = time.monotonic()
                logger.info("任务调度进程已恢复 pid=%s", supervisor.pid)
    finally:
        if supervisor is not None:
            _stop_task_supervisor(supervisor)


def _start_task_supervisor(app):
    from app.tasks.supervisor import wait_for_supervisor

    command, environment = python_module_command(
        "app.bootstrap.supervisor", root_dir=app.config["ROOT_DIR"]
    )
    supervisor = subprocess.Popen(
        [
            *command,
            "--parent-pid",
            str(os.getpid()),
            "--watch-stdin",
        ],
        cwd=PROJECT_ROOT,
        env=environment,
        stdin=subprocess.PIPE,
        start_new_session=False,
    )
    try:
        if wait_for_supervisor(
            app, supervisor, timeout=SUPERVISOR_START_TIMEOUT_SECONDS
        ):
            return supervisor
    except BaseException:
        _stop_task_supervisor(supervisor)
        raise

    exit_code = supervisor.poll()
    reason = "等待就绪超时" if exit_code is None else f"子进程退出，退出码={exit_code}"
    _stop_task_supervisor(supervisor)
    task_log = Path(app.instance_path) / "logs" / "task.log"
    raise RuntimeError(
        f"任务调度进程启动失败：{reason}，启动 PID={supervisor.pid}。"
        f"请查看控制台前面的子进程异常和任务日志：{task_log}"
    )


def _stop_task_supervisor(supervisor) -> None:
    if supervisor.stdin is not None:
        supervisor.stdin.close()
    if supervisor.poll() is not None:
        return
    try:
        supervisor.wait(timeout=SUPERVISOR_STOP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        logger.warning("任务调度进程未在期限内退出，准备终止 pid=%s", supervisor.pid)
        supervisor.kill()
        supervisor.wait(timeout=3)


if __name__ == "__main__":
    run_entrypoint(main)
