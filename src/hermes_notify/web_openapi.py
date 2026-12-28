"""OpenAPI 3.1.0 specification generator for `hermes-notify-web`."""

from __future__ import annotations

from typing import Any

from . import __version__


def _json_response(description: str, example: dict[str, Any] | None = None) -> dict[str, Any]:
    content: dict[str, Any] = {"schema": {"type": "object"}}
    if example is not None:
        content["example"] = example
    return {"description": description, "content": {"application/json": content}}


def build_openapi_spec(*, server_url: str = "/") -> dict[str, Any]:
    """Return an OpenAPI 3.1.0 document covering every public route."""
    auth_req = [{"cookieAuth": []}, {"bearerAuth": []}]
    error_resp = _json_response("Error response", {"error": "detail"})
    unauth_resp = _json_response("Authentication required", {"error": "authentication required"})

    return {
        "openapi": "3.1.0",
        "info": {
            "title": "hermes-notify Dashboard API",
            "version": __version__,
            "description": (
                "Shared Discord outbox, kind-based router, cubrid-ci-watch poller, "
                "and systemd unit status/control API."
            ),
        },
        "servers": [{"url": server_url}],
        "components": {
            "securitySchemes": {
                "cookieAuth": {"type": "apiKey", "in": "cookie", "name": "hermes_notify_web_auth"},
                "bearerAuth": {"type": "http", "scheme": "bearer"},
            }
        },
        "paths": {
            "/healthz": {
                "get": {
                    "summary": "Health probe",
                    "responses": {"200": _json_response("Service healthy", {"ok": True})},
                }
            },
            "/api/status": {
                "get": {
                    "summary": "Full status snapshot",
                    "parameters": [
                        {
                            "name": "refresh",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string", "enum": ["0", "1"]},
                        }
                    ],
                    "responses": {"200": _json_response("Status snapshot")},
                }
            },
            "/api/notifications": {
                "get": {
                    "summary": "Filterable notification outbox history",
                    "parameters": [
                        {"name": "state", "in": "query", "schema": {"type": "string"}},
                        {"name": "kind", "in": "query", "schema": {"type": "string"}},
                        {"name": "target", "in": "query", "schema": {"type": "string"}},
                        {"name": "pr", "in": "query", "schema": {"type": "integer"}},
                        {"name": "q", "in": "query", "schema": {"type": "string"}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 50}},
                        {"name": "offset", "in": "query", "schema": {"type": "integer", "default": 0}},
                    ],
                    "responses": {"200": _json_response("Paginated notification list")},
                }
            },
            "/api/routes": {
                "get": {
                    "summary": "Configured kind->target routes and known kinds",
                    "responses": {"200": _json_response("Routing table")},
                }
            },
            "/api/services": {
                "get": {
                    "summary": "Allowlisted systemd user services and timers",
                    "responses": {"200": _json_response("Managed unit states")},
                }
            },
            "/api/logs": {
                "get": {
                    "summary": "Recent journald logs for an allowlisted unit",
                    "parameters": [
                        {"name": "unit", "in": "query", "schema": {"type": "string"}},
                        {"name": "lines", "in": "query", "schema": {"type": "integer", "default": 80}},
                    ],
                    "responses": {"200": _json_response("Journal log text"), "400": error_resp},
                }
            },
            "/api/auth/status": {
                "get": {
                    "summary": "Check whether write controls are unlocked",
                    "responses": {"200": _json_response("Auth status")},
                }
            },
            "/api/auth/login": {
                "post": {
                    "summary": "Authenticate write session with token",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["token"],
                                    "properties": {"token": {"type": "string"}},
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Authenticated"), "401": unauth_resp},
                }
            },
            "/api/auth/logout": {
                "post": {
                    "summary": "Clear write session cookie",
                    "responses": {"200": _json_response("Logged out")},
                }
            },
            "/api/settings": {
                "post": {
                    "summary": "Update delivery_enabled, enable_ci_watch, enable_work_tracker, or default_target",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "delivery_enabled": {"type": "boolean"},
                                        "drop_when_paused": {"type": "boolean"},
                                        "enable_ci_watch": {"type": "boolean"},
                                        "enable_work_tracker": {"type": "boolean"},
                                        "default_target": {"type": "string"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Updated settings"), "400": error_resp, "401": unauth_resp},
                }
            },
            "/api/outbox/flush": {
                "post": {
                    "summary": "Flush pending outbox rows",
                    "security": auth_req,
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "target": {"type": "string"},
                                        "force": {"type": "boolean"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Flush summary"), "401": unauth_resp},
                }
            },
            "/api/outbox/tick": {
                "post": {
                    "summary": "Run one cubrid-ci-watch tick and flush cycle",
                    "security": auth_req,
                    "responses": {"200": _json_response("Tick summary"), "401": unauth_resp},
                }
            },
            "/api/outbox/test": {
                "post": {
                    "summary": "Enqueue and optionally flush a test notification",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "kind": {"type": "string"},
                                        "title": {"type": "string"},
                                        "summary": {"type": "string"},
                                        "target": {"type": "string"},
                                        "flush": {"type": "boolean"},
                                        "force": {"type": "boolean"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Enqueued test card"), "400": error_resp, "401": unauth_resp},
                }
            },
            "/api/outbox/resolve": {
                "post": {
                    "summary": "Resolve an unknown notification to sent or pending",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["dedupe_key", "outcome", "reason"],
                                    "properties": {
                                        "dedupe_key": {"type": "string"},
                                        "outcome": {"type": "string", "enum": ["sent", "pending"]},
                                        "reason": {"type": "string"},
                                        "reroute": {"type": "boolean"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Resolved row"), "400": error_resp, "401": unauth_resp},
                }
            },
            "/api/outbox/dismiss": {
                "post": {
                    "summary": "Dismiss one pending/unknown notification or all pending rows",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["reason"],
                                    "properties": {
                                        "dedupe_key": {"type": "string"},
                                        "all_pending": {"type": "boolean"},
                                        "reason": {"type": "string"},
                                    },
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Dismiss result"), "400": error_resp, "401": unauth_resp},
                }
            },
            "/api/routes/set": {
                "post": {
                    "summary": "Set or update a kind->target route",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["kind", "target"],
                                    "properties": {"kind": {"type": "string"}, "target": {"type": "string"}},
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Updated routes"), "400": error_resp, "401": unauth_resp},
                }
            },
            "/api/routes/unset": {
                "post": {
                    "summary": "Remove a kind->target route",
                    "security": auth_req,
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["kind"],
                                    "properties": {"kind": {"type": "string"}},
                                }
                            }
                        },
                    },
                    "responses": {"200": _json_response("Updated routes"), "400": error_resp, "401": unauth_resp},
                }
            },
            "/api/routes/check": {
                "post": {
                    "summary": "Verify configured Discord targets via `hermes send --list discord`",
                    "security": auth_req,
                    "responses": {"200": _json_response("Route check report"), "401": unauth_resp},
                }
            },
            "/api/services/{unit}/action": {
                "post": {
                    "summary": "Start, stop, restart, or trigger an allowlisted systemd unit",
                    "security": auth_req,
                    "parameters": [{"name": "unit", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "required": ["action"],
                                    "properties": {
                                        "action": {
                                            "type": "string",
                                            "enum": ["start", "stop", "restart", "trigger"],
                                        }
                                    },
                                }
                            }
                        },
                    },
                    "responses": {
                        "200": _json_response("Updated unit status"),
                        "400": error_resp,
                        "401": unauth_resp,
                    },
                }
            },
        },
    }
