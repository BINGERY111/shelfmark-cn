"""Flask API routes for OTA auto-update checking, downloading, and applying."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from flask import jsonify, request

from shelfmark.core import ota

if TYPE_CHECKING:
    from collections.abc import Callable

    from flask import Flask
    from werkzeug.wrappers import Response


def register_ota_routes(
    app: Flask,
    login_required: Callable[..., Any],
) -> None:
    """Register ``/api/ota/*`` endpoints."""

    @app.route("/api/ota/status", methods=["GET"])
    @login_required
    def api_ota_status() -> Response:
        return jsonify(ota.get_ota_status())

    @app.route("/api/ota/check", methods=["POST"])
    @login_required
    def api_ota_check() -> Response:
        data = request.get_json(silent=True) or {}
        if isinstance(data, dict) and isinstance(data.get("repo"), str) and data["repo"].strip():
            ota.save_ota_config({"repo": data["repo"]})
        status = ota.check_for_updates(force=True)
        return jsonify(status)

    @app.route("/api/ota/download", methods=["POST"])
    @login_required
    def api_ota_download() -> Response:
        status = ota.start_ota_download()
        return jsonify(status)

    @app.route("/api/ota/apply", methods=["POST"])
    @login_required
    def api_ota_apply() -> tuple[Response, int]:
        payload, code = ota.apply_ota_update()
        return jsonify(payload), code

    @app.route("/api/ota/config", methods=["PUT"])
    @login_required
    def api_ota_config() -> Response | tuple[Response, int]:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "请求体必须为 JSON 对象"}), 400
        cfg = ota.save_ota_config(data)
        return jsonify({"success": True, "config": cfg, "status": ota.get_ota_status()})
