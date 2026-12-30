"""在临时数据库中测量任务详情加载、Excel 生成与批量审核。"""

import io
import json
import time
import tracemalloc
from pathlib import Path

from flask import Flask
from openpyxl import load_workbook

from app.persistence.connection import close_db, get_db
from app.persistence.schema import init_db
from app.reporting.constants import REPORT_ACCEPTANCE_LABEL, REPORT_EXPORT_SHEET_NAME
from app.reporting.excel import _load_report_excel_reviews, build_report_workbook
from app.web.task_queries import load_task
from scripts.benchmark_workspace import benchmark_workspace


def measure(db, callback):
    selects = 0
    write_start = None
    write_seconds = 0

    def trace(sql):
        nonlocal selects, write_start, write_seconds
        if sql.lstrip().startswith("SELECT"):
            selects += 1
        if sql.startswith("BEGIN"):
            write_start = time.perf_counter()
        if sql.startswith("COMMIT") and write_start is not None:
            write_seconds += time.perf_counter() - write_start
            write_start = None

    db.set_trace_callback(trace)
    started = time.perf_counter()
    try:
        value = callback()
        return value, {
            "seconds": round(time.perf_counter() - started, 4),
            "selects": selects,
            "write_seconds": round(write_seconds, 4),
        }
    finally:
        db.set_trace_callback(None)


def benchmark():
    init_db()
    db = get_db()
    body = "汉字" * 500_000
    report = json.dumps(
        [
            {
                "code": f"check-{j}",
                "name": f"检查{j}",
                "structured_report": {
                    "summary": "检查完成",
                    "items": [
                        {
                            "status": "issue",
                            "description": f"参数不一致 {j}-{i}",
                            "excerpt": f"API {j}/{i}",
                        }
                        for i in range(30)
                    ],
                },
            }
            for j in range(6)
        ],
        ensure_ascii=False,
    )
    with db:
        db.executemany(
            """INSERT INTO tasks (ip,owner_subject,original_filename,stored_filename,
                file_type,file_size,checks_json,model_name,api_base,status,document_text,
                result_json,created_at,updated_at)
            VALUES ('127.0.0.1','ip:127.0.0.1','示例.txt','sample.txt','txt',1,'[]',
                    'test','https://example.invalid','completed',?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
            [(body, report)] * 12,
        )
    tracemalloc.start()
    try:
        tasks, loading = measure(db, lambda: [load_task(i) for i in range(1, 13)])
        loading["peak_mib"] = round(tracemalloc.get_traced_memory()[1] / 1024**2, 2)
    finally:
        tracemalloc.stop()
    task = tasks[0]
    output, export = measure(db, lambda: build_report_workbook(task))
    workbook = load_workbook(output)
    payload = io.BytesIO()
    try:
        sheet = workbook[REPORT_EXPORT_SHEET_NAME]
        col = [cell.value for cell in sheet[1]].index(REPORT_ACCEPTANCE_LABEL) + 1
        for number in range(2, sheet.max_row + 1):
            sheet.cell(number, col).value = "认可"
        workbook.save(payload)
    finally:
        workbook.close()
        output.close()
    actor = {"subject": "ip:127.0.0.1", "source": "ip", "name": "测试"}
    count, review = measure(
        db, lambda: _load_report_excel_reviews(task, payload.getvalue(), actor=actor)
    )
    events = db.execute(
        "SELECT COUNT(*) FROM report_review_events WHERE decision='accepted'"
    ).fetchone()[0]
    if count != 180 or events != count:
        raise RuntimeError("标注条数或保存的审核结果与预期不一致")
    return {
        "tasks": len(tasks),
        "chars_per_task": len(body),
        "reviews": count,
        "load": loading,
        "export": export,
        "import": review,
    }


if __name__ == "__main__":
    with benchmark_workspace("reports") as root:
        app = Flask(__name__)
        app.config["DATABASE"] = str(Path(root) / "test.sqlite3")
        app.teardown_appcontext(close_db)
        with app.test_request_context("/", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
            print(json.dumps(benchmark(), indent=2))
