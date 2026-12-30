from app.web.auth import register_auth_routes
from app.web.final_reviews import register_final_review_routes
from app.web.guide import register_guide_routes
from app.web.models import register_models_routes
from app.web.overview import register_overview_routes
from app.web.permissions import register_permission_routes
from app.web.presentation import register_presentation_routes
from app.web.settings import register_settings_routes
from app.web.task_routes import register_task_routes


def register_routes(app):
    register_presentation_routes(app)
    register_auth_routes(app)
    register_guide_routes(app)
    register_task_routes(app)
    register_models_routes(app)
    register_overview_routes(app)
    register_settings_routes(app)
    register_permission_routes(app)
    register_final_review_routes(app)
