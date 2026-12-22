from __future__ import annotations

import os
import subprocess
from typing import Any

# Strictly allowlisted remediation actions. Everything else escalates.
ALLOWED_ACTIONS: dict[str, tuple[str, str]] = {
    "start_postgres": ("start", "postgres"),
    "start_valkey": ("start", "valkey"),
    "restart_app": ("restart", "app"),
}

DEFAULT_PROJECT = os.getenv("LAB_COMPOSE_PROJECT", "payment_lab")
EXECUTOR_TIMEOUT_S = 15.0


def _find_existing_container(project: str, service: str) -> str | None:
    res = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
        timeout=EXECUTOR_TIMEOUT_S,
        check=False,
    )
    if res.returncode != 0:
        return None
    ids = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
    return ids[0] if ids else None


def is_allowlisted_action(action: str | None) -> bool:
    return bool(action and action.strip().lower() in ALLOWED_ACTIONS)


def execute_action(
    action: str | None,
    *,
    approved: bool,
    project: str = DEFAULT_PROJECT,
) -> dict[str, Any]:
    """Execute an allowlisted docker start/restart on an existing container only.

    Never calls `docker compose up`. Anything outside the allowlist or unapproved
    does not execute any container command.
    """
    normalized = (action or "").strip().lower()
    if not is_allowlisted_action(normalized):
        return {
            "action": normalized or "escalate",
            "status": "escalated",
            "executed": False,
            "detail": "Action is not in the automated allowlist; escalate to operator.",
        }

    if not approved:
        return {
            "action": normalized,
            "status": "rejected",
            "executed": False,
            "detail": "Operator did not approve the proposed action.",
        }

    docker_op, service = ALLOWED_ACTIONS[normalized]
    try:
        cid = _find_existing_container(project, service)
        if not cid:
            return {
                "action": normalized,
                "status": "failed",
                "executed": False,
                "detail": f"Existing container for service '{service}' not found in project '{project}'.",
            }

        res = subprocess.run(
            ["docker", docker_op, cid],
            capture_output=True,
            text=True,
            timeout=EXECUTOR_TIMEOUT_S,
            check=False,
        )
        if res.returncode != 0:
            return {
                "action": normalized,
                "status": "failed",
                "executed": True,
                "detail": (res.stderr.strip() or res.stdout.strip() or f"docker {docker_op} failed")[:300],
            }
        return {
            "action": normalized,
            "status": "succeeded",
            "executed": True,
            "detail": f"Executed docker {docker_op} on existing '{service}' container.",
        }
    except subprocess.TimeoutExpired:
        return {
            "action": normalized,
            "status": "failed",
            "executed": True,
            "detail": f"Timeout executing docker {docker_op} on '{service}'.",
        }
    except Exception as exc:
        return {
            "action": normalized,
            "status": "failed",
            "executed": False,
            "detail": f"{type(exc).__name__}: {exc}"[:300],
        }
