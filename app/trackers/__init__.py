from flask import Blueprint

trackers_bp = Blueprint("trackers", __name__, url_prefix="/trackers")

from . import routes  # noqa: E402, F401
