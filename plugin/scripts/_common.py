"""Shared helpers for the Weni harness deterministic script layer.

These utilities resolve project paths, locate the virtual environment binaries,
and read/write the run state. Keeping them here avoids duplicating logic across
the individual scripts (init_run, update_state, run_eval, etc.).
"""

from __future__ import annotations

# Standard library
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

PHASES = [
    {"num": "00", "key": "intake", "name": "Intake", "agent": "orchestrator", "artifact": "00-intake.md", "optional": False},
    {"num": "01", "key": "plan", "name": "Plan", "agent": "planner", "artifact": "01-plan.md", "optional": False},
    {"num": "02", "key": "implement", "name": "Implement", "agent": "implementer", "artifact": "02-implementation.md", "optional": False},
    {"num": "03", "key": "test", "name": "Test", "agent": "tester", "artifact": "03-tests.md", "optional": False},
    {"num": "04", "key": "review", "name": "Review", "agent": "reviewer", "artifact": "04-review.md", "optional": False},
    {"num": "05", "key": "docs", "name": "Docs", "agent": "docs-writer", "artifact": "05-docs.md", "optional": False},
]

VALID_STATUSES = ("pending", "in-progress", "done", "failed", "skipped")
OPEN_STATUSES = ("pending", "in-progress")


def project_root() -> Path:
    """Return the user's project root (where `agents/` and `.harness/` live).

    The scripts ship inside the plugin, so the project is not derived from
    `__file__`: it is `$CLAUDE_PROJECT_DIR` when set (hooks), else the current
    directory (scripts are always run from the project root).
    """
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()


def runs_dir() -> Path:
    """Return the directory that holds all runs."""
    return project_root() / ".harness" / "runs"


def agents_root() -> Path:
    """Return the workspace directory that holds every collaborator agent.

    Each collaborator lives in its own subfolder (`agents/<slug>/`) with its own `agent_definition.yaml`, `tools/`, and eval.
    A project with a single agent simply has one subfolder. This keeps the agent
    code isolated from the harness config and lets `weni project push` run from a
    single collaborator folder so only that agent is uploaded to CX Platform.
    """
    return project_root() / "agents"


def list_agent_slugs() -> list[str]:
    """Return the slugs of every collaborator folder that holds a definition."""
    root = agents_root()
    if not root.exists():
        return []
    slugs = [
        path.name
        for path in sorted(root.iterdir())
        if path.is_dir() and (path / "agent_definition.yaml").exists()
    ]
    return slugs


def resolve_agent_dir(slug: str | None = None) -> Path:
    """Resolve a single collaborator folder under `agents/`.

    With an explicit slug, return `agents/<slug>` (whether or not it exists yet,
    so the implementer can create it). Without a slug, auto-detect when exactly
    one collaborator exists; otherwise raise, asking the caller to pass --target.
    """
    if slug:
        return agents_root() / slug

    slugs = list_agent_slugs()
    if len(slugs) == 1:
        return agents_root() / slugs[0]
    if not slugs:
        raise SystemExit(
            "No collaborator agent found under agents/. Pass --target <slug> "
            "(the implementer creates agents/<slug>/ on first run)."
        )
    raise SystemExit(
        "Multiple collaborator agents found under agents/: "
        + ", ".join(slugs)
        + ". Pass --target <slug> to select one."
    )


def agent_dir(slug: str | None = None) -> Path:
    """Backward-compatible alias that resolves a single collaborator folder."""
    return resolve_agent_dir(slug)


# Files that change what the deployed agent does. Edits to tests, eval plans, docs,
# or local secrets do not require a redeploy.
DEPLOYABLE_PATTERNS = ("agent_definition.yaml", "requirements.txt", "tools/**/*.py", "tools/**/requirements.txt")


def deployable_hash(slug: str | None) -> str:
    """Return a fingerprint of the files that `weni project push` uploads for an agent."""
    root = agent_dir(slug)
    digest = hashlib.sha256()
    files = sorted({path for pattern in DEPLOYABLE_PATTERNS for path in root.glob(pattern) if path.is_file()})
    for path in files:
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def deployments_path() -> Path:
    """Return the file where the harness records what it pushed, per collaborator."""
    return project_root() / ".harness" / "deployments.json"


def load_deployments() -> dict:
    """Load the deployment records ({slug: {project, hash, pushed_at}})."""
    path = deployments_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_deployments(records: dict) -> None:
    """Persist the deployment records."""
    deployments_path().parent.mkdir(parents=True, exist_ok=True)
    deployments_path().write_text(json.dumps(records, indent=2), encoding="utf-8")


def record_deployment(slug: str, project: str) -> None:
    """Record that `slug`, as it is on disk now, is deployed to `project`.

    A push does not change whether the agent is assigned to the Manager, so the
    recorded assignment is kept.
    """
    records = load_deployments()
    record = records.get(slug, {})
    record.update({
        "project": project,
        "hash": deployable_hash(slug),
        "pushed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    records[slug] = record
    save_deployments(records)


def deployment_status(slug: str, project: str) -> str:
    """Return DEPLOYED, NOT_DEPLOYED (never pushed here), or STALE (local changes since)."""
    record = load_deployments().get(slug)
    if not record or record.get("project") != project or "hash" not in record:
        return "NOT_DEPLOYED"
    return "DEPLOYED" if record["hash"] == deployable_hash(slug) else "STALE"


ASSIGNMENT_STATUSES = ("assigned", "unassigned")
ASSIGNMENT_SOURCES = ("harness", "user", "preexisting")


def record_assignment(slug: str, project: str, status: str, by: str, run_id: str) -> dict:
    """Record whether `slug` is assigned to the Manager of `project` (overwrites, never appends).

    Requires a deployment of `slug` to that same project: assigning on the platform
    needs the pushed agent, and a pre-deploy record could make a later eval look ready.
    """
    records = load_deployments()
    record = records.get(slug) or {}
    if record.get("project") != project or "hash" not in record:
        raise SystemExit(f"{slug} is not recorded as deployed to project {project}; run deploy.py first.")
    record["assignment"] = {
        "status": status,
        "by": by,
        "run_id": run_id,
        "project": project,
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_deployments(records)
    return record["assignment"]


def is_assigned(slug: str, project: str) -> bool:
    """Return True when `slug` is recorded as assigned in `project` (other projects don't count)."""
    assignment = (load_deployments().get(slug) or {}).get("assignment") or {}
    return assignment.get("status") == "assigned" and assignment.get("project") == project


def platform_session_path() -> Path:
    """Return the file that opens a browser session for the Chrome guard hook."""
    return project_root() / ".harness" / "platform_session.json"


def venv_bin(name: str) -> Path:
    """Return the path to an executable inside the project virtual environment."""
    bin_dir = "Scripts" if os.name == "nt" else "bin"
    suffix = ".exe" if os.name == "nt" else ""
    return project_root() / ".venv" / bin_dir / f"{name}{suffix}"


# --- Isolated Weni CLI per project folder ---------------------------------
# The Weni CLI keeps its login AND its current project in Path.home()/.weni_cli,
# shared by every terminal and Claude session: `weni project use` in one session
# silently retargets deploys in all the others. Running the CLI with
# HOME=<project>/.weni_home gives each folder its own state. The user's login is
# copied once from ~/.weni_cli; afterwards the folder keeps its own project.
_WENI_WRAPPER = """#!/bin/sh
# Weni CLI isolated for this folder (login + current project in .weni_home/.weni_cli).
DIR="$(cd "$(dirname "$0")" && pwd)"
HOME="$DIR" exec "$DIR/../.venv/bin/weni" "$@"
"""


def weni_home() -> Path:
    """Folder that acts as HOME for this project's Weni CLI."""
    return project_root() / ".weni_home"


def weni_config() -> Path:
    """This project's Weni CLI config (token + current project)."""
    return weni_home() / ".weni_cli"


def ensure_weni_home() -> Path:
    """Create .weni_home (login copied once from ~/.weni_cli) and its `weni` wrapper."""
    import shutil

    home = weni_home()
    home.mkdir(exist_ok=True)
    local_cfg = weni_config()
    global_cfg = Path(os.path.expanduser("~")) / ".weni_cli"
    if not local_cfg.exists() and global_cfg.exists() and global_cfg.resolve() != local_cfg.resolve():
        shutil.copy2(global_cfg, local_cfg)
    if local_cfg.exists():
        os.chmod(local_cfg, 0o600)
    wrapper = home / "weni"
    if not wrapper.exists() or wrapper.read_text(encoding="utf-8") != _WENI_WRAPPER:
        wrapper.write_text(_WENI_WRAPPER, encoding="utf-8")
        wrapper.chmod(0o755)
    gitignore = project_root() / ".gitignore"
    lines = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.exists() else []
    if ".weni_home/" not in lines:
        gitignore.write_text("\n".join(lines + [".weni_home/"]) + "\n", encoding="utf-8")
    return home


def weni_env() -> dict:
    """Environment for every `weni` subprocess: HOME points at this project's .weni_home."""
    ensure_weni_home()
    env = dict(os.environ)
    env["HOME"] = str(weni_home())
    return env


def slugify(text: str) -> str:
    """Convert free text into a short, filesystem-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    words = slug.split("-")
    return "-".join(words[:6]) or "run"


def state_json_path(run_dir: Path) -> Path:
    """Return the path to the machine-readable run state file."""
    return Path(run_dir) / "STATE.json"


def state_md_path(run_dir: Path) -> Path:
    """Return the path to the human-readable run state snapshot."""
    return Path(run_dir) / "STATE.md"


def load_state(run_dir: Path) -> dict:
    """Load the machine-readable run state."""
    with open(state_json_path(run_dir), "r", encoding="utf-8") as state_file:
        return json.load(state_file)


def save_state(run_dir: Path, state: dict) -> None:
    """Persist the run state to STATE.json and re-render STATE.md."""
    state["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(state_json_path(run_dir), "w", encoding="utf-8") as state_file:
        json.dump(state, state_file, indent=2)
    render_state_md(run_dir, state)


def current_phase_label(state: dict) -> str:
    """Return a readable label for the first non-completed phase."""
    for phase in state["phases"]:
        if phase["status"] in OPEN_STATUSES:
            return f"{int(phase['num'])}. {phase['name']}"
    return "complete"


def render_state_md(run_dir: Path, state: dict) -> None:
    """Render STATE.md from the machine-readable state (whole-file rewrite)."""
    rows = []
    for phase in state["phases"]:
        artifact = phase["artifact"] if phase["status"] == "done" else "—"
        rows.append(
            f"| {int(phase['num'])} | {phase['name']:<9} | {phase['agent']:<12} | "
            f"{phase['status']:<11} | {artifact} |"
        )
    table = "\n".join(rows)

    blockers = state.get("blockers") or []
    blockers_md = "\n".join(f"- {item}" for item in blockers) if blockers else "- None"

    lines = [
        f"# Run State — {state['run_id']}",
        "",
        f"Feature: {state['feature']}",
        f"Target agent: {state.get('target', '—')}",
        f"Mode: {state.get('mode', 'standard')}",
        f"Started: {state['started']} | Updated: {state['updated']}",
        f"Current phase: {current_phase_label(state)} | Checkpoint: {state.get('checkpoint', '—')}",
        "",
        "## Phases",
        "| # | Phase     | Agent        | Status      | Artifact          |",
        "|---|-----------|--------------|-------------|-------------------|",
        table,
        "",
        "## Current focus",
        state.get("focus", "—"),
        "",
        "## Open decisions / blockers",
        blockers_md,
        "",
        "## Resume hint",
        state.get("resume_hint", "—"),
        "",
    ]
    with open(state_md_path(run_dir), "w", encoding="utf-8") as md_file:
        md_file.write("\n".join(lines))


def find_phase(state: dict, selector: str) -> dict:
    """Find a phase by its numeric prefix (e.g. '02') or key (e.g. 'plan')."""
    selector = selector.lstrip("0") or "0"
    for phase in state["phases"]:
        if phase["key"] == selector or str(int(phase["num"])) == selector:
            return phase
    raise SystemExit(f"Unknown phase selector: {selector}")


def latest_open_run(target: str | None = None) -> Path | None:
    """Return the most recent run directory that still has open phases.

    When `target` is given, only runs whose recorded target agent matches it are
    considered, so collaborators can be resumed independently.
    """
    base = runs_dir()
    if not base.exists():
        return None
    candidates = sorted(
        (path for path in base.iterdir() if path.is_dir() and state_json_path(path).exists()),
        reverse=True,
    )
    for run_dir in candidates:
        state = load_state(run_dir)
        if target and state.get("target") != target:
            continue
        if any(phase["status"] in OPEN_STATUSES for phase in state["phases"]):
            return run_dir
    return None


def _reexec_in_venv() -> None:
    """Re-run the calling script with the project .venv python when it exists.

    Lets every script be invoked as `python3 "$PLUGIN/scripts/<x>.py` while still
    getting the venv's dependencies (PyYAML). No-op when already inside the venv.
    """
    venv_python = venv_bin("python")
    if os.environ.get("HARNESS_IN_VENV") or not venv_python.exists():
        return
    if Path(sys.prefix).resolve() == (project_root() / ".venv").resolve():
        return
    os.environ["HARNESS_IN_VENV"] = "1"
    os.execv(str(venv_python), [str(venv_python), *sys.argv])


_reexec_in_venv()
