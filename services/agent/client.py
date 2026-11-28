"""Bounded local API gateway. Writes require caller-owned durable intent keys."""

import base64
import http.client
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from pvi_core.kernel.types import PVIError
from pvi_core.platform.http_io import read_bounded
from services.desktop.runtime_controller import RuntimeController, _NoRedirect


@dataclass(frozen=True)
class Operation:
    method: str
    path: str
    write: bool = False
    response: str = "json"


OPERATIONS = {
    "readiness": Operation("GET", "/api/backend/readiness"),
    "readiness_check": Operation("POST", "/api/backend/readiness/check"),
    "runtime": Operation("GET", "/api/runtime/status"),
    "capabilities": Operation("GET", "/api/capabilities"),
    "schema": Operation("GET", "/api/openapi.json"),
    "libraries": Operation("GET", "/api/libraries"),
    "register_library": Operation("POST", "/api/libraries", True),
    "search": Operation("POST", "/api/browse/query"),
    "personal_library": Operation("GET", "/api/browse/personal"),
    "visual_search": Operation("POST", "/api/search/visual"),
    "similar_search": Operation("POST", "/api/search/similar"),
    "hybrid_search": Operation("POST", "/api/search/hybrid"),
    "asset": Operation("GET", "/api/assets/{asset_id}"),
    "asset_tags": Operation("GET", "/api/assets/{asset_id}/tags"),
    "published_tags": Operation("GET", "/api/browse/assets/{asset_id}/published-tags"),
    "people_neighbors": Operation("GET", "/api/people/neighbors"),
    "prediction_items": Operation("GET", "/api/tags/prediction-runs/{run_id}/items"),
    "thumbnail": Operation("GET", "/api/assets/{asset_id}/thumbnail", response="image"),
    "ingest_options": Operation("GET", "/api/ingest/options"),
    "source_context": Operation("GET", "/api/ingest/source-context"),
    "prepare_import": Operation("POST", "/api/ingest/preparations", True),
    "preparation": Operation("GET", "/api/ingest/preparations/{preparation_id}"),
    "preparation_items": Operation("GET", "/api/ingest/preparations/{preparation_id}/items"),
    "cancel_preparation": Operation("POST", "/api/ingest/preparations/{preparation_id}/cancel", True),
    "accept_import": Operation("POST", "/api/ingest/batches", True),
    "batches": Operation("GET", "/api/ingest/batches"),
    "batch": Operation("GET", "/api/ingest/batches/{batch_id}"),
    "batch_items": Operation("GET", "/api/ingest/batches/{batch_id}/items"),
    "tag_batch": Operation("POST", "/api/ingest/batches/{batch_id}/tag", True),
    "retry_batch": Operation("POST", "/api/ingest/batches/{batch_id}/retry", True),
    "cancel_batch": Operation("POST", "/api/ingest/batches/{batch_id}/cancel", True),
    "profiles": Operation("GET", "/api/tags/prediction-profiles"),
    "prediction_settings": Operation("GET", "/api/tags/prediction-settings"),
    "set_prediction_settings": Operation("POST", "/api/tags/prediction-settings", True),
    "projection_readiness": Operation("GET", "/api/tags/projections/readiness"),
    "prepare_projection": Operation("POST", "/api/tags/projections/rebuild", True),
    "predictors": Operation("GET", "/api/tags/predictors"),
    "vocabularies": Operation("GET", "/api/tags/vocabularies"),
    "model_label_catalogue": Operation("GET", "/api/tags/predictors/{fingerprint}/catalogue"),
    "model_label_manifest": Operation("GET", "/api/tags/predictors/{fingerprint}/labels"),
    "concepts": Operation("GET", "/api/tags/concepts"),
    "create_concept": Operation("POST", "/api/tags/concepts", True),
    "resolve_tag_name": Operation("GET", "/api/tags/resolve-name"),
    "user_tag_aliases": Operation("GET", "/api/tags/user-aliases"),
    "preview_tag_alias": Operation("POST", "/api/tags/user-aliases/preview"),
    "add_tag_alias": Operation("POST", "/api/tags/user-aliases", True),
    "retract_tag_alias": Operation("POST", "/api/tags/user-aliases/{alias_id}/retract", True),
    "create_vocabulary": Operation("POST", "/api/tags/vocabularies", True),
    "create_profile": Operation("POST", "/api/tags/prediction-profiles", True),
    "model_sources": Operation("GET", "/api/tags/model-sources"),
    "source_sets": Operation("GET", "/api/tags/source-sets"),
    "source_set_state": Operation("GET", "/api/tags/source-set-state"),
    "create_source_set": Operation("POST", "/api/tags/source-sets", True),
    "preview_source_set": Operation("POST", "/api/tags/source-sets/{source_set_id}/preview"),
    "activate_source_set": Operation("POST", "/api/tags/source-sets/{source_set_id}/activate", True),
    "preview_prediction": Operation("POST", "/api/tags/predictions/preview-selection"),
    "predict": Operation("POST", "/api/tags/prediction-runs", True),
    "prediction": Operation("GET", "/api/tags/prediction-runs/{run_id}"),
    "jobs": Operation("GET", "/api/jobs"),
    "job": Operation("GET", "/api/jobs/{job_id}"),
    "job_items": Operation("GET", "/api/jobs/{job_id}/items"),
    "cancel_job": Operation("POST", "/api/jobs/{job_id}/cancel", True),
    "retry_job": Operation("POST", "/api/jobs/{job_id}/retry", True),
    "resolve": Operation("POST", "/api/operations/resolve"),
}


def describe_operations():
    return {
        name: {
            "method": op.method,
            "path": op.path,
            "requires_operation_key": op.write,
            "response": op.response,
        }
        for name, op in OPERATIONS.items()
    }


class AgentClient:
    def __init__(self, settings):
        self.settings = settings.model_copy(deep=True)
        self.runtime = RuntimeController()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def diagnose(self, check_models=False):
        import hashlib

        from services.agent.diagnostics import inspect_configuration

        config = inspect_configuration(self.settings)
        result = {
            "diagnostics_version": 1,
            "configuration": config,
            "backend": None,
            "state": config["state"],
            "next_actions": config["next_actions"],
        }
        if config["state"] != "CURRENT":
            return result
        try:
            backend = self.call("readiness_check" if check_models else "readiness")
        except PVIError as exc:
            return result | {
                "state": "BACKEND_OFFLINE"
                if exc.code == "AGENT_BACKEND_UNAVAILABLE"
                else "BACKEND_API_UNSUPPORTED"
                if exc.status in {404, 405}
                else "BACKEND_CHECK_FAILED",
                "error": {"code": exc.code, "message": exc.message},
                "next_actions": ["Start or restart matching PVI backend; retry diagnosis"],
            }
        if (
            not isinstance(backend, dict)
            or backend.get("readiness_version") != 1
            or not isinstance(backend.get("config_digest"), str)
        ):
            return result | {
                "state": "BACKEND_PROTOCOL_INVALID",
                "next_actions": ["Restart with the matching backend build"],
            }
        matches = (
            backend["config_digest"] == hashlib.sha256(self.settings.model_dump_json().encode()).hexdigest()
        )
        return result | {
            "backend": backend,
            "config_matches_running": matches,
            "state": "READY" if matches else "CONFIG_DIFFERS",
            "next_actions": []
            if matches
            else ["Use the running config, or explicitly stop and restart with this config"],
        }

    @staticmethod
    def route(spec, path):
        route = spec.path
        fields = re.findall(r"\{(\w+)\}", route)
        if not isinstance(path, dict) or set(path) != set(fields):
            raise PVIError("AGENT_PATH_INVALID", "Path arguments must match the operation", 422)
        for field in fields:
            value = path[field]
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
                raise PVIError("AGENT_PATH_INVALID", "Invalid entity identifier", 422)
            route = route.replace("{" + field + "}", value)
        return route

    def thumbnail(self, asset_id):
        return self.call("thumbnail", path={"asset_id": asset_id})

    def call(self, operation, *, body=None, path=None, query=None, operation_key=None):
        if any(value is not None and not isinstance(value, dict) for value in (body, path, query)):
            raise PVIError("AGENT_ARGUMENT_INVALID", "body, path and query must be JSON objects", 422)
        if operation not in OPERATIONS:
            raise PVIError("AGENT_OPERATION_UNKNOWN", "Use operations to discover supported calls", 422)
        spec = OPERATIONS[operation]
        if spec.write and (
            not isinstance(operation_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", operation_key)
        ):
            raise PVIError(
                "OPERATION_KEY_REQUIRED",
                "Persist one unique operation_key per write intent; reuse it only for the identical request",
                422,
            )
        route = self.route(spec, path or {})
        if spec.method == "GET" and body is not None:
            raise PVIError("AGENT_BODY_INVALID", "GET operations use query, not body", 422)
        if spec.method == "POST" and query:
            raise PVIError("AGENT_QUERY_INVALID", "POST operations use body", 422)
        try:
            raw = json.dumps(body if body is not None else {}, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, TypeError) as exc:
            raise PVIError("AGENT_BODY_INVALID", "Body must be finite JSON data", 422) from exc
        if len(raw) > 65536:
            raise PVIError("AGENT_BODY_TOO_LARGE", "Request exceeds 64KiB", 422)
        session = self.runtime.probe(self.settings)
        if not session:
            raise PVIError(
                "AGENT_BACKEND_UNAVAILABLE",
                "Start the configured PVI API and worker first; no session was assumed from a stale file",
                503,
            )
        parsed = urllib.parse.urlsplit(session["url"])
        token = urllib.parse.parse_qs(parsed.fragment).get("token", [""])[0]
        url = f"http://127.0.0.1:{self.settings.api.port}" + route
        if query:
            url += "?" + urllib.parse.urlencode(query, doseq=True)
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if spec.write:
            headers["Idempotency-Key"] = operation_key
        request = urllib.request.Request(
            url, data=raw if spec.method == "POST" else None, headers=headers, method=spec.method
        )
        try:
            maximum = 1024**2 if spec.response == "image" else 8 * 1024**2
            with self.opener.open(request, timeout=30) as response:
                data = read_bounded(response, maximum)
                mime = response.headers.get_content_type() if spec.response == "image" else None
            if len(data) > maximum:
                if spec.write:
                    raise PVIError(
                        "RESULT_UNKNOWN",
                        "Response exceeded limit; resolve original operation before retrying",
                        502,
                        operation_key=operation_key,
                        path=route,
                    )
                raise PVIError("AGENT_RESPONSE_TOO_LARGE", "Use bounded pagination", 502)
            if spec.response == "image":
                if mime != "image/png" or not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise PVIError("AGENT_MEDIA_INVALID", "Expected an existing PNG thumbnail", 502)
                return {
                    "asset_id": path["asset_id"],
                    "mime_type": mime,
                    "byte_length": len(data),
                    "data_base64": base64.b64encode(data).decode("ascii"),
                }
            return json.loads(data)
        except urllib.error.HTTPError as exc:
            if spec.write and exc.code >= 500:
                exc.close()
                raise PVIError(
                    "RESULT_UNKNOWN",
                    "Resolve the original operation key before retrying",
                    503,
                    operation_key=operation_key,
                    path=route,
                ) from exc
            try:
                error = json.loads(read_bounded(exc, 65536)).get("error", {})
            except (ValueError, AttributeError, OSError, http.client.HTTPException):
                error = {}
            finally:
                exc.close()
            if not isinstance(error, dict):
                error = {}
            raise PVIError(
                error.get("code", "API_ERROR"),
                error.get("message", "API request rejected"),
                exc.code,
                api_details=error.get("details") if isinstance(error.get("details"), dict) else {},
            ) from exc
        except (OSError, urllib.error.URLError, ValueError, http.client.HTTPException) as exc:
            code = "RESULT_UNKNOWN" if spec.write else "AGENT_READ_FAILED"
            raise PVIError(
                code,
                "Resolve the original operation before a write retry"
                if spec.write
                else "Backend read failed; retry the read",
                503,
                operation_key=operation_key,
                path=route,
            ) from exc
