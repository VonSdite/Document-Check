"""超级管理员发起误报分析，按当前模型所属身份隔离历史记录。"""

import json
import threading
import time

from flask import current_app, jsonify, request, url_for

from app.infrastructure.network import outbound_network_config
from app.models.client import run_rule_analysis
from app.models.errors import LLMError
from app.models.providers.contracts import ProviderError
from app.models.service import _find_enabled_model, get_enabled_models
from app.persistence.connection import get_db, now_text
from app.tasks.rule_analysis import SYSTEM, parse_report, prepare
from app.web.auth import _current_user_identity, admin_required


def _response(data, status=200):
    response = jsonify(data)
    response.headers["Cache-Control"] = "private, no-store"
    return response, status


def _finish(job, report=None, error=None):
    with get_db() as db:
        db.execute(
            """UPDATE rule_analyses SET status=?, report_json=?, error=?
               WHERE id=? AND status='running'""",
            (
                "failed" if error else "completed",
                json.dumps(report, ensure_ascii=False),
                error,
                job,
            ),
        )


def _analyze(app, job, model, network, content, files):
    with app.app_context():
        try:
            raw = run_rule_analysis(
                model=model, network=network, instructions=SYSTEM, content=content
            )
            report = parse_report(raw, files)
        except ProviderError as exc:
            _finish(job, error=str(exc))
        except LLMError as exc:
            _finish(
                job,
                error="模型认证失败，请检查模型配置。"
                if exc.authentication_failed
                else "模型请求失败，请检查模型服务、网络或超时配置。",
            )
        except ValueError:
            _finish(job, error="模型返回的分析报告格式不完整，请重试或更换模型。")
        except Exception:
            _finish(job, error="分析未完成，请检查模型配置后重试。")
        else:
            _finish(job, report=report)


def _expire(owner):
    db = get_db()
    if db.execute(
        "SELECT 1 FROM rule_analyses WHERE owner_subject=? AND status='running' AND expires_at<=?",
        (owner, time.time()),
    ).fetchone():
        with db:
            db.execute(
                """UPDATE rule_analyses SET status='failed', error='任务超时或进程中断，请重新分析。'
                WHERE owner_subject=? AND status='running' AND expires_at<=?""",
                (owner, time.time()),
            )


def _start(owner, model, metadata, content, files):
    size = len(SYSTEM) + len(content)
    if size > model["max_input_chars"]:
        raise ValueError(
            f"本次输入共 {size} 字，超过模型上限 {model['max_input_chars']} 字，请减少样本或选择更大容量的模型。"
        )
    metadata.update(model=f"{model['provider_name']} · {model['model_name']}")
    app = current_app._get_current_object()
    network = outbound_network_config()
    with get_db() as db:
        result = db.execute(
            """INSERT INTO rule_analyses(owner_subject, created_at,expires_at,status,metadata_json)
               VALUES(?,?,?,'running',?) ON CONFLICT DO NOTHING""",
            (
                owner,
                now_text(),
                int(time.time()) + max(3600, model["request_timeout"] * 4),
                json.dumps(metadata, ensure_ascii=False),
            ),
        )
        if not result.rowcount:
            raise ValueError("已有分析正在进行，请在分析记录中查看。")
        job = result.lastrowid
    try:
        threading.Thread(
            target=_analyze,
            args=(app, job, model, network, content, files),
            name=f"rule-analysis-{job}",
            daemon=True,
        ).start()
    except RuntimeError:
        _finish(job, error="启动失败，请重试。")
    return _response({"id": job}, 202)


def _history(owner):
    job = request.args.get("id", type=int)
    if "id" in request.args:
        if not job or not 0 < job < 2**63:
            raise ValueError("分析记录编号无效。")
        row = (
            get_db()
            .execute(
                "SELECT * FROM rule_analyses WHERE owner_subject=? AND id=?",
                (owner, job),
            )
            .fetchone()
        )
        if not row:
            return _response({"error": "找不到分析记录。"}, 404)
        return _response(
            {
                **json.loads(row["metadata_json"]),
                "id": row["id"],
                "created": row["created_at"],
                "status": row["status"],
                "report": json.loads(row["report_json"] or "null"),
                "error": row["error"],
            }
        )
    rows = get_db().execute(
        """SELECT id,status,created_at,metadata_json FROM rule_analyses
        WHERE owner_subject=? ORDER BY id DESC LIMIT 50""",
        (owner,),
    )
    return _response(
        {
            "history": [
                {
                    "id": r["id"],
                    "created": r["created_at"],
                    "status": r["status"],
                    "name": json.loads(r["metadata_json"])["name"],
                }
                for r in rows
            ]
        }
    )


def register_rule_analysis(app, scope):
    @app.route(f"{app.config['ADMIN_URL']}/rules/analysis", methods=["GET", "POST"])
    @admin_required
    def admin_rule_analysis():
        owner = _current_user_identity().subject
        _expire(owner)
        try:
            if request.method == "GET":
                return _history(owner)
            data = request.get_json(silent=True)
            if not isinstance(data, dict) or data.get("action") not in (
                "preview",
                "start",
            ):
                raise ValueError("请选择需要分析的误报。")
            if data.get("action") == "preview":
                result = prepare(scope(data), data)
                result["models"] = [
                    {
                        "value": m["id"],
                        "label": f"{m['provider_name']} · {m['model_name']}"
                        + ("（关闭思考）" if m["force_disable_thinking"] else ""),
                    }
                    for m in get_enabled_models(owner)
                ]
                result["modelsUrl"] = url_for("admin_models")
                return _response(result)
            model = _find_enabled_model(str(data.get("model") or ""), owner)
            if not model:
                raise ValueError("请选择当前账号可用的模型。")
            return _start(owner, model, *prepare(scope(data), data, submit=True))
        except ValueError as exc:
            return _response({"error": str(exc)}, 400)
