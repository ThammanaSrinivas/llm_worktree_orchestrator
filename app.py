import json
import os
import re
import shlex
import sqlite3
import subprocess
import traceback
from datetime import datetime

from flask import Flask, g, jsonify, render_template, request

app = Flask(__name__)
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "orchestrator.db")


@app.errorhandler(500)
def handle_500(e):
    traceback.print_exc()
    return jsonify({"error": "Internal server error"}), 500


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db:
        db.close()


def init_db():
    db = sqlite3.connect(DATABASE)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS task (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            title          TEXT NOT NULL,
            description    TEXT NOT NULL DEFAULT '',
            branch_name    TEXT NOT NULL,
            worktree_path  TEXT NOT NULL,
            repo_path      TEXT NOT NULL DEFAULT '',
            mode           TEXT NOT NULL DEFAULT 'autopilot'
                           CHECK(mode IN ('autopilot','interactive')),
            status         TEXT NOT NULL DEFAULT 'queued'
                           CHECK(status IN ('queued','in_progress','implemented','merged','dropped','failed')),
            created_at     TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    # Migration: add columns if missing (for existing DBs)
    try:
        db.execute("SELECT repo_path FROM task LIMIT 1")
    except sqlite3.OperationalError:
        db.execute("ALTER TABLE task ADD COLUMN repo_path TEXT NOT NULL DEFAULT ''")
    try:
        db.execute("SELECT mode FROM task LIMIT 1")
    except sqlite3.OperationalError:
        db.execute("ALTER TABLE task ADD COLUMN mode TEXT NOT NULL DEFAULT 'autopilot'")
    db.commit()
    db.close()


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def git(repo_path, *args):
    result = subprocess.run(
        ["git", *args], cwd=repo_path, capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip()}")
    return result


def create_worktree(repo_path, base_branch, branch_name, worktree_path):
    git(repo_path, "worktree", "add", "-b", branch_name, worktree_path, base_branch)


def remove_worktree(repo_path, worktree_path, branch_name):
    if os.path.isdir(worktree_path):
        git(repo_path, "worktree", "remove", worktree_path, "--force")
    git(repo_path, "worktree", "prune")
    try:
        git(repo_path, "branch", "-D", branch_name)
    except RuntimeError:
        pass


def auto_commit(worktree_path):
    result = subprocess.run(
        ["git", "status", "--porcelain"], cwd=worktree_path,
        capture_output=True, text=True,
    )
    if result.stdout.strip():
        subprocess.run(["git", "add", "-A"], cwd=worktree_path, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "Auto-commit remaining changes before merge"],
            cwd=worktree_path, capture_output=True, text=True,
        )


EXCLUDE_FILES = {"CLAUDE.md"}
EXCLUDE_DIRS = {".claude"}


def _is_excluded(filepath):
    """Check if a filepath should be excluded from diffs."""
    parts = filepath.split("/")
    basename = parts[-1]
    if basename in EXCLUDE_FILES:
        return True
    for part in parts:
        if part in EXCLUDE_DIRS:
            return True
    return False


def stage_changes(repo_path, base_branch, branch_name, worktree_path):
    if os.path.isdir(worktree_path):
        auto_commit(worktree_path)

    # Get list of changed files, filter out excluded ones
    names_result = git(repo_path, "diff", "--name-only", base_branch, branch_name)
    changed_files = [f for f in names_result.stdout.strip().splitlines() if f and not _is_excluded(f)]
    if not changed_files:
        raise RuntimeError("No changes to apply (only excluded files changed)")

    # Generate binary-safe diff for only the non-excluded files
    diff_result = git(repo_path, "diff", "--binary", base_branch, branch_name, "--", *changed_files)
    if not diff_result.stdout.strip():
        raise RuntimeError("No changes to apply")

    apply_result = subprocess.run(
        ["git", "apply", "--index", "--whitespace=nowarn"],
        cwd=repo_path, input=diff_result.stdout,
        capture_output=True, text=True,
    )
    if apply_result.returncode != 0:
        raise RuntimeError(f"apply failed: {apply_result.stderr.strip()}")


_launch_timestamps = {}  # task_path -> last launch time

def open_terminal_at(path, mode="autopilot"):
    safe_path = shlex.quote(path)

    # Debounce: ignore if launched within the last 5 seconds
    now = datetime.now().timestamp()
    last = _launch_timestamps.get(path, 0)
    if now - last < 5:
        return
    _launch_timestamps[path] = now

    # Check if claude is already running in this directory
    result = subprocess.run(
        ["lsof", "+D", path, "-c", "claude", "-t"],
        capture_output=True, text=True,
    )
    if result.stdout.strip():
        subprocess.run(["osascript", "-e",
            'tell application "Terminal" to activate'])
        return

    # Build claude command based on mode
    if mode == "autopilot":
        claude_cmd = "claude --dangerously-skip-permissions"
    else:
        claude_cmd = "claude"

    script = (
        'tell application "Terminal"\n'
        '  activate\n'
        '  do script "cd ' + safe_path + " && " + claude_cmd + '"\n'
        'end tell'
    )
    subprocess.run(["osascript", "-e", script])


def open_in_ide(path, ide):
    """Open worktree in the specified IDE using macOS open -a."""
    app_names = {
        "cursor": ["Cursor"],
        "intellij": ["IntelliJ IDEA", "IntelliJ IDEA CE", "IntelliJ IDEA Ultimate"],
        "vscode": ["Visual Studio Code"],
    }
    candidates = app_names.get(ide)
    if not candidates:
        raise RuntimeError(f"Unknown IDE: {ide}")
    for app in candidates:
        result = subprocess.run(
            ["open", "-a", app, path],
            capture_output=True, text=True,
        )
        if result.returncode == 0:
            return
    raise RuntimeError(f"Failed to open IDE. Tried: {', '.join(candidates)}")


def sanitize_branch_name(title):
    name = title.lower().strip()
    name = re.sub(r"[^a-z0-9]+", "-", name)
    name = name.strip("-")[:50]
    return f"task/{name}"


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _get_config_values():
    db = get_db()
    rows = db.execute("SELECT key, value FROM config").fetchall()
    cfg = {r["key"]: r["value"] for r in rows}
    return cfg.get("repo_path"), cfg.get("base_branch")


def _get_repo_history():
    db = get_db()
    row = db.execute("SELECT value FROM config WHERE key = 'repo_history'").fetchone()
    if row:
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return []
    return []


def _add_to_repo_history(repo_path, base_branch):
    history = _get_repo_history()
    # Remove existing entry for same path (will re-add at top)
    history = [h for h in history if h["repo_path"] != repo_path]
    history.insert(0, {"repo_path": repo_path, "base_branch": base_branch})
    # Keep last 20
    history = history[:20]
    db = get_db()
    db.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('repo_history', ?)",
        (json.dumps(history),),
    )
    db.commit()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/config", methods=["GET"])
def get_config():
    db = get_db()
    rows = db.execute("SELECT key, value FROM config WHERE key IN ('repo_path', 'base_branch', 'ide')").fetchall()
    cfg = {r["key"]: r["value"] for r in rows}
    cfg["history"] = _get_repo_history()
    return jsonify(cfg)


@app.route("/api/config", methods=["POST"])
def save_config():
    data = request.get_json()
    repo_path = data.get("repo_path", "").strip()
    base_branch = data.get("base_branch", "").strip()

    if not repo_path or not os.path.isdir(repo_path):
        return jsonify({"error": "Invalid repository path"}), 400
    try:
        git(repo_path, "rev-parse", "--git-dir")
    except RuntimeError:
        return jsonify({"error": "Not a git repository"}), 400
    try:
        git(repo_path, "rev-parse", "--verify", base_branch)
    except RuntimeError:
        return jsonify({"error": f"Branch '{base_branch}' does not exist"}), 400

    ide = data.get("ide", "cursor").strip()
    if ide not in ("cursor", "intellij", "vscode"):
        ide = "cursor"

    db = get_db()
    db.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('repo_path', ?)", (repo_path,))
    db.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('base_branch', ?)", (base_branch,))
    db.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('ide', ?)", (ide,))
    db.commit()

    _add_to_repo_history(repo_path, base_branch)

    return jsonify({"repo_path": repo_path, "base_branch": base_branch, "ide": ide})


@app.route("/api/tasks", methods=["GET"])
def list_tasks():
    repo_path, _ = _get_config_values()
    db = get_db()
    if repo_path:
        rows = db.execute(
            "SELECT * FROM task WHERE repo_path = ? ORDER BY id DESC", (repo_path,)
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM task ORDER BY id DESC").fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/tasks", methods=["POST"])
def create_task():
    repo_path, base_branch = _get_config_values()
    if not repo_path:
        return jsonify({"error": "Configure repository settings first"}), 400

    data = request.get_json()
    title = data.get("title", "").strip()
    description = data.get("description", "").strip()
    mode = data.get("mode", "autopilot").strip()
    if mode not in ("autopilot", "interactive"):
        mode = "autopilot"
    if not title:
        return jsonify({"error": "Title is required"}), 400

    branch_name = sanitize_branch_name(title)

    db = get_db()
    existing = db.execute(
        "SELECT id FROM task WHERE branch_name = ? AND status NOT IN ('dropped', 'merged')",
        (branch_name,),
    ).fetchone()
    if existing:
        count = db.execute(
            "SELECT COUNT(*) as c FROM task WHERE branch_name LIKE ?",
            (branch_name + "%",),
        ).fetchone()["c"]
        branch_name = f"{branch_name}-{count + 1}"

    worktree_dir = os.path.join(repo_path, ".worktrees")
    os.makedirs(worktree_dir, exist_ok=True)
    worktree_path = os.path.join(worktree_dir, branch_name.replace("/", "-"))

    try:
        create_worktree(repo_path, base_branch, branch_name, worktree_path)
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400

    # Write CLAUDE.md so Claude picks up task context
    with open(os.path.join(worktree_path, "CLAUDE.md"), "w") as f:
        f.write(f"# Task: {title}\n\n{description}\n")

    # For autopilot mode, write .claude/settings.local.json to skip the permissions prompt
    if mode == "autopilot":
        claude_dir = os.path.join(worktree_path, ".claude")
        os.makedirs(claude_dir, exist_ok=True)
        settings_path = os.path.join(claude_dir, "settings.local.json")
        with open(settings_path, "w") as f:
            json.dump({"skipDangerousModePermissionPrompt": True}, f)

    # Exclude CLAUDE.md from git tracking via local exclude
    git_dir = git(worktree_path, "rev-parse", "--git-dir").stdout.strip()
    exclude_dir = os.path.join(git_dir, "info")
    os.makedirs(exclude_dir, exist_ok=True)
    exclude_path = os.path.join(exclude_dir, "exclude")
    exclude_content = ""
    if os.path.exists(exclude_path):
        with open(exclude_path, "r") as f:
            exclude_content = f.read()
    if "CLAUDE.md" not in exclude_content:
        with open(exclude_path, "a") as f:
            f.write("\nCLAUDE.md\n.claude/\n")

    # Add .worktrees to .gitignore if needed
    gitignore_path = os.path.join(repo_path, ".gitignore")
    if os.path.exists(gitignore_path):
        with open(gitignore_path, "r") as f:
            content = f.read()
        if ".worktrees" not in content:
            with open(gitignore_path, "a") as f:
                f.write("\n.worktrees/\n")
    else:
        with open(gitignore_path, "w") as f:
            f.write(".worktrees/\n")

    now = datetime.now().isoformat()
    cursor = db.execute(
        "INSERT INTO task (title, description, branch_name, worktree_path, repo_path, mode, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
        (title, description, branch_name, worktree_path, repo_path, mode, now, now),
    )
    db.commit()

    task = db.execute("SELECT * FROM task WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return jsonify(dict(task)), 201


@app.route("/api/tasks/<int:task_id>/launch", methods=["POST"])
def launch_task(task_id):
    db = get_db()
    task = db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if not task:
        return jsonify({"error": "Task not found"}), 404
    if task["status"] not in ("queued", "in_progress"):
        return jsonify({"error": f"Cannot launch task in '{task['status']}' status"}), 400

    open_terminal_at(task["worktree_path"], task["mode"])

    if task["status"] == "queued":
        now = datetime.now().isoformat()
        db.execute("UPDATE task SET status = 'in_progress', updated_at = ? WHERE id = ?", (now, task_id))
        db.commit()

    return jsonify({"ok": True, "status": "in_progress"})


@app.route("/api/tasks/<int:task_id>/open-ide", methods=["POST"])
def open_ide_task(task_id):
    db = get_db()
    task = db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if not task:
        return jsonify({"error": "Task not found"}), 404
    if not os.path.isdir(task["worktree_path"]):
        return jsonify({"error": "Worktree directory not found"}), 400

    # Get IDE from config
    ide_row = db.execute("SELECT value FROM config WHERE key = 'ide'").fetchone()
    ide = ide_row["value"] if ide_row else "cursor"

    try:
        open_in_ide(task["worktree_path"], ide)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    return jsonify({"ok": True, "ide": ide})


@app.route("/api/tasks/<int:task_id>/status", methods=["POST"])
def update_task_status(task_id):
    db = get_db()
    task = db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if not task:
        return jsonify({"error": "Task not found"}), 404

    data = request.get_json()
    new_status = data.get("status")
    allowed = {"queued": ["in_progress"], "in_progress": ["implemented"]}
    if new_status not in allowed.get(task["status"], []):
        return jsonify({"error": f"Cannot transition from '{task['status']}' to '{new_status}'"}), 400

    now = datetime.now().isoformat()
    db.execute("UPDATE task SET status = ?, updated_at = ? WHERE id = ?", (new_status, now, task_id))
    db.commit()
    return jsonify({"ok": True, "status": new_status})


@app.route("/api/tasks/<int:task_id>/preview", methods=["GET"])
def preview_task(task_id):
    """Return diff summary and conflict warnings before staging."""
    repo_path, base_branch = _get_config_values()
    if not repo_path:
        return jsonify({"error": "Configure repository settings first"}), 400

    db = get_db()
    task = db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if not task:
        return jsonify({"error": "Task not found"}), 404

    # Auto-commit pending changes so we see everything
    if os.path.isdir(task["worktree_path"]):
        auto_commit(task["worktree_path"])

    # Get per-file diff stats (--numstat gives machine-readable added/removed lines)
    try:
        stat_result = git(repo_path, "diff", "--numstat", base_branch, task["branch_name"])
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400

    files = []
    task_files = set()
    for line in stat_result.stdout.strip().splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            added, removed, filepath = parts
            if _is_excluded(filepath):
                continue
            added = int(added) if added != "-" else 0
            removed = int(removed) if removed != "-" else 0
            files.append({"file": filepath, "added": added, "removed": removed})
            task_files.add(filepath)

    total_added = sum(f["added"] for f in files)
    total_removed = sum(f["removed"] for f in files)

    # --- Conflict detection ---
    conflicts = []

    # 1. Check if base branch has moved since this task branched off
    try:
        merge_base = git(repo_path, "merge-base", base_branch, task["branch_name"]).stdout.strip()
        base_head = git(repo_path, "rev-parse", base_branch).stdout.strip()
        base_moved = merge_base != base_head
    except RuntimeError:
        base_moved = False

    if base_moved:
        # Find which files changed on base branch since the fork point
        try:
            base_changes = git(repo_path, "diff", "--name-only", merge_base, base_branch)
            base_changed_files = set(base_changes.stdout.strip().splitlines())
            overlapping = task_files & base_changed_files
            if overlapping:
                conflicts.append({
                    "type": "base_moved",
                    "severity": "high",
                    "message": f"Base branch has diverged. {len(overlapping)} file(s) modified in both branches.",
                    "files": sorted(overlapping),
                })
            else:
                conflicts.append({
                    "type": "base_moved",
                    "severity": "low",
                    "message": "Base branch has new commits, but no overlapping files. Safe to stage.",
                    "files": [],
                })
        except RuntimeError:
            conflicts.append({
                "type": "base_moved",
                "severity": "medium",
                "message": "Base branch has diverged. Could not determine overlapping files.",
                "files": [],
            })

    # 2. Check if working directory already has staged changes that overlap
    try:
        staged_result = git(repo_path, "diff", "--cached", "--name-only")
        staged_files = set(staged_result.stdout.strip().splitlines())
        staged_overlap = task_files & staged_files
        if staged_overlap:
            conflicts.append({
                "type": "staged_overlap",
                "severity": "high",
                "message": f"{len(staged_overlap)} file(s) already staged in working directory. Staging this task may overwrite them.",
                "files": sorted(staged_overlap),
            })
    except RuntimeError:
        pass

    # 3. Check if working directory has unstaged modifications that overlap
    try:
        unstaged_result = git(repo_path, "diff", "--name-only")
        unstaged_files = set(unstaged_result.stdout.strip().splitlines())
        unstaged_overlap = task_files & unstaged_files
        if unstaged_overlap:
            conflicts.append({
                "type": "unstaged_overlap",
                "severity": "medium",
                "message": f"{len(unstaged_overlap)} file(s) have uncommitted changes in working directory.",
                "files": sorted(unstaged_overlap),
            })
    except RuntimeError:
        pass

    return jsonify({
        "files": files,
        "total_added": total_added,
        "total_removed": total_removed,
        "total_files": len(files),
        "conflicts": conflicts,
    })


@app.route("/api/tasks/<int:task_id>/stage", methods=["POST"])
def stage_task(task_id):
    repo_path, base_branch = _get_config_values()
    if not repo_path:
        return jsonify({"error": "Configure repository settings first"}), 400

    db = get_db()
    task = db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if not task:
        return jsonify({"error": "Task not found"}), 404
    if task["status"] != "implemented":
        return jsonify({"error": f"Cannot stage task in '{task['status']}' status"}), 400

    now = datetime.now().isoformat()
    try:
        stage_changes(repo_path, base_branch, task["branch_name"], task["worktree_path"])
    except Exception as e:
        traceback.print_exc()
        db.execute("UPDATE task SET status = 'failed', updated_at = ? WHERE id = ?", (now, task_id))
        db.commit()
        return jsonify({"error": f"Stage failed: {e}"}), 400

    try:
        remove_worktree(repo_path, task["worktree_path"], task["branch_name"])
    except RuntimeError:
        pass

    db.execute("UPDATE task SET status = 'merged', updated_at = ? WHERE id = ?", (now, task_id))
    db.commit()
    return jsonify({"ok": True, "status": "merged"})


@app.route("/api/tasks/<int:task_id>/drop", methods=["POST"])
def drop_task(task_id):
    repo_path, _ = _get_config_values()
    if not repo_path:
        return jsonify({"error": "Configure repository settings first"}), 400

    db = get_db()
    task = db.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
    if not task:
        return jsonify({"error": "Task not found"}), 404
    if task["status"] in ("merged", "dropped"):
        return jsonify({"error": f"Task already {task['status']}"}), 400

    try:
        remove_worktree(repo_path, task["worktree_path"], task["branch_name"])
    except RuntimeError:
        pass

    now = datetime.now().isoformat()
    db.execute("UPDATE task SET status = 'dropped', updated_at = ? WHERE id = ?", (now, task_id))
    db.commit()
    return jsonify({"ok": True, "status": "dropped"})


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5111)
