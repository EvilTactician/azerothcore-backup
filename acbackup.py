#!/usr/bin/env python3
"""
AzerothCore Backup (acbackup)

Makes a snapshot of an AzerothCore server: every database (each in its own file),
the .conf files, Docker files, custom SQL and a record of the core and every module
(repository, branch, commit, plus local changes and local-only modules).

Settings live in backup.conf next to this script (copy backup.conf.dist to start).
Uses only the Python standard library, so it runs wherever Python 3.8+ does.
"""

import argparse
import configparser
import datetime
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

VERSION = "0.1.1"

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = SCRIPT_DIR / "backup.conf"

SYSTEM_DATABASES = {"information_schema", "performance_schema", "mysql", "sys"}

# Folders never worth copying when picking up untracked files from a module
JUNK_DIRS = {".git", "__pycache__", "node_modules", "build", ".venv", "venv", ".idea", ".vscode"}
UNTRACKED_FILE_LIMIT = 5 * 1024 * 1024  # 5 MB per file

RACES = {1: "Human", 2: "Orc", 3: "Dwarf", 4: "Night Elf", 5: "Undead", 6: "Tauren",
         7: "Gnome", 8: "Troll", 10: "Blood Elf", 11: "Draenei"}
CLASSES = {1: "Warrior", 2: "Paladin", 3: "Hunter", 4: "Rogue", 5: "Priest", 6: "Death Knight",
           7: "Shaman", 8: "Mage", 9: "Warlock", 11: "Druid"}

LINE = "==========================================="


class BackupError(Exception):
    pass


def info(msg):
    print(msg, flush=True)


def warn(msg):
    print(f"⚠️  {msg}", flush=True)


def human_size(num):
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def expand(path_text):
    """Expand ~ and environment variables. Empty stays empty."""
    path_text = (path_text or "").strip()
    if not path_text:
        return None
    return Path(os.path.expandvars(os.path.expanduser(path_text)))


def split_list(text):
    """Comma- or newline-separated list from a config value."""
    return [item.strip() for item in re.split(r"[,\n]", text or "") if item.strip()]


def strip_credentials(url):
    """Remove user:password@ from a remote URL so tokens never end up in the backup summary."""
    return re.sub(r"(://)[^/@]+@", r"\1", url or "")


def run(cmd, cwd=None, check=True, input_text=None, env=None):
    result = subprocess.run(cmd, cwd=cwd, input=input_text, capture_output=True, text=True, env=env)
    if check and result.returncode != 0:
        raise BackupError(f"Command failed: {' '.join(cmd)}\n{result.stderr.strip()}")
    return result


# --------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------

class Settings:
    def __init__(self, path):
        if not path.is_file():
            raise BackupError(f"No config found at {path}. Copy backup.conf.dist to backup.conf and fill it in.")
        parser = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=None)
        parser.optionxform = str  # keep key case
        parser.read(path, encoding="utf-8")

        def get(section, key, default=""):
            return parser.get(section, key, fallback=default).strip()

        self.server_name = re.sub(r"[^A-Za-z0-9_-]", "", get("General", "ServerName", "AzerothCore")) or "AzerothCore"
        self.mode = get("General", "Mode", "docker").lower()
        if self.mode not in ("docker", "native"):
            raise BackupError(f"Mode must be 'docker' or 'native', not '{self.mode}'.")
        self.source_dir = expand(get("General", "SourceDir", "~/azerothcore"))
        self.config_dir = expand(get("General", "ConfigDir")) or (self.source_dir / "env" / "dist" / "etc")
        self.destination = expand(get("General", "Destination"))
        if not self.destination:
            raise BackupError("Destination is not set in backup.conf.")
        self.temp_dir = expand(get("General", "TempDir"))
        self.keep_backups = max(1, int(get("General", "KeepBackups", "5") or 5))
        self.keep_world = max(1, int(get("General", "KeepWorldBackups", "2") or 2))

        self.compose_dir = expand(get("Docker", "ComposeDir")) or self.source_dir
        self.docker_files = split_list(get("Docker", "DockerFiles", "docker-compose.yml, docker-compose.override.yml, .env"))
        self.db_container = get("Docker", "DatabaseContainer", "ac-database")
        self.db_service = get("Docker", "DatabaseService", "ac-database")
        self.world_container = get("Docker", "WorldserverContainer", "ac-worldserver")

        self.db_host = get("Database", "Host", "127.0.0.1")
        self.db_port = get("Database", "Port", "3306")
        self.db_user = get("Database", "User", "root")
        self.db_password = parser.get("Database", "Password", fallback="")  # not stripped: spaces may matter
        self.mysqldump = get("Database", "MysqlDump", "mysqldump")
        self.mysql = get("Database", "Mysql", "mysql")
        self.auth_db = get("Database", "AuthDatabase", "acore_auth")
        self.characters_db = get("Database", "CharactersDatabase", "acore_characters")
        self.world_db = get("Database", "WorldDatabase", "acore_world")
        self.skip_dbs = set(split_list(get("Database", "SkipDatabases")))
        self.bot_prefix = get("Database", "RandomBotAccountPrefix", "rndbot")

        self.extra_paths = [expand(p) for p in split_list(get("Files", "ExtraPaths"))]


# --------------------------------------------------------------------------------------
# Database access (Docker or native)
# --------------------------------------------------------------------------------------

class Database:
    """Runs mysql/mysqldump either inside the database container or on this machine.
    The password goes in a small option file, never on the command line."""

    def __init__(self, settings, work_dir):
        self.s = settings
        self.work_dir = work_dir
        self.option_file = None          # path that mysql/mysqldump read
        self.local_option_file = None
        self.started_container = False

    # ---- Docker helpers
    def _docker(self, *args, check=True):
        return run(["docker", *args], check=check)

    def _container_running(self, name):
        result = self._docker("inspect", "-f", "{{.State.Running}}", name, check=False)
        return result.returncode == 0 and result.stdout.strip() == "true"

    def worldserver_running(self):
        if self.s.mode != "docker":
            return False
        return self._container_running(self.s.world_container)

    def start(self):
        if self.s.mode == "docker":
            if shutil.which("docker") is None:
                raise BackupError("The docker command wasn't found.")
            if not self._container_running(self.s.db_container):
                info(f"🐳 The database container isn't running, starting only {self.s.db_service} for the backup...")
                run(["docker", "compose", "up", "-d", self.s.db_service], cwd=str(self.s.compose_dir))
                self.started_container = True
                self._wait_for_database()
        self._write_option_file()
        self.query("SELECT 1")  # fail early on bad credentials

    def _wait_for_database(self):
        for _ in range(60):
            result = self._docker("exec", self.s.db_container, "mysqladmin", "ping", "--silent", check=False)
            if result.returncode == 0:
                time.sleep(2)  # give it a moment past the first ping
                return
            time.sleep(2)
        raise BackupError("The database container didn't become ready within 2 minutes.")

    def _password(self):
        if self.s.db_password:
            return self.s.db_password
        if self.s.mode == "docker":
            result = self._docker("exec", self.s.db_container, "printenv", "MYSQL_ROOT_PASSWORD", check=False)
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.rstrip("\n")
        raise BackupError("No database password: set Password in backup.conf.")

    def _write_option_file(self):
        password = self._password().replace("\\", "\\\\")  # option files treat \ as an escape
        lines = ["[client]", f"user={self.s.db_user}", f'password="{password}"']
        if self.s.mode == "native":
            lines += [f"host={self.s.db_host}", f"port={self.s.db_port}"]
        self.local_option_file = self.work_dir / "acbackup-client.cnf"
        self.local_option_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.chmod(self.local_option_file, 0o600)
        if self.s.mode == "docker":
            self.option_file = f"/tmp/acbackup-{os.getpid()}.cnf"
            self._docker("cp", str(self.local_option_file), f"{self.s.db_container}:{self.option_file}")
            self._docker("exec", self.s.db_container, "chmod", "600", self.option_file, check=False)
            self.local_option_file.unlink()
            self.local_option_file = None
        else:
            self.option_file = str(self.local_option_file)

    def _command(self, tool, *args):
        """mysql/mysqldump command line; --defaults-extra-file must come first."""
        program = {"mysql": self.s.mysql, "mysqldump": self.s.mysqldump}[tool]
        if self.s.mode == "docker":
            program = tool
        cmd = [program, f"--defaults-extra-file={self.option_file}", *args]
        if self.s.mode == "docker":
            cmd = ["docker", "exec", "-i", self.s.db_container, *cmd]
        return cmd

    def query(self, sql):
        """Returns rows as lists of strings (tab separated output)."""
        result = run(self._command("mysql", "-N", "-B", "-e", sql))
        return [line.split("\t") for line in result.stdout.splitlines() if line]

    def list_databases(self):
        return [row[0] for row in self.query("SHOW DATABASES") if row[0] not in SYSTEM_DATABASES]

    def dump(self, database, target):
        """Dump one database to a .sql.gz file and check it really finished."""
        cmd = self._command("mysqldump", "--single-transaction", "--quick", "--routines", "--triggers",
                            "--events", "--hex-blob", "--no-tablespaces",
                            "--default-character-set=utf8mb4", database)
        tail = b""
        with open(target, "wb") as raw, \
                gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=6) as gz:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            while True:
                chunk = proc.stdout.read(1024 * 1024)
                if not chunk:
                    break
                gz.write(chunk)
                tail = (tail + chunk)[-512:]
            stderr = proc.stderr.read().decode("utf-8", "replace")
            proc.wait()
        if proc.returncode != 0:
            errors = "\n".join(l for l in stderr.splitlines() if "[Warning]" not in l)
            raise BackupError(f"Dumping {database} failed:\n{errors.strip()}")
        if b"-- Dump completed" not in tail:
            raise BackupError(f"The dump of {database} looks incomplete (no 'Dump completed' line at the end).")
        verify_gzip(target)

    def stop(self):
        if self.s.mode == "docker" and self.option_file:
            self._docker("exec", self.s.db_container, "rm", "-f", self.option_file, check=False)
        if self.local_option_file and self.local_option_file.exists():
            self.local_option_file.unlink()
        self.option_file = None
        if self.started_container:
            info(f"🐳 Stopping {self.s.db_service} again...")
            run(["docker", "compose", "stop", self.s.db_service], cwd=str(self.s.compose_dir), check=False)
            self.started_container = False


def verify_gzip(path):
    """Read the whole file back so gzip checks its CRC; raises on corruption."""
    try:
        with gzip.open(path, "rb") as handle:
            while handle.read(4 * 1024 * 1024):
                pass
    except (OSError, EOFError) as exc:
        raise BackupError(f"{path.name} is damaged: {exc}")


# --------------------------------------------------------------------------------------
# Source code: core and modules
# --------------------------------------------------------------------------------------

def git(repo, *args, check=False):
    return run(["git", "-C", str(repo), *args], check=check)


def git_out(repo, *args):
    result = git(repo, *args)
    return result.stdout.strip() if result.returncode == 0 else ""


def copy_untracked(repo, target, include_ignored):
    """Copy files git doesn't track (small ones, junk folders skipped). Returns (copied, skipped)."""
    args = ["ls-files", "--others", "--exclude-standard", "-z"]
    names = [n for n in git_out(repo, *args).split("\0") if n]
    if include_ignored:
        names += [n for n in git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "-z")
                  .stdout.split("\0") if n]
    copied, skipped = [], []
    for name in sorted(set(names)):
        source = repo / name
        if any(part in JUNK_DIRS for part in Path(name).parts) or not source.is_file():
            continue
        if source.stat().st_size > UNTRACKED_FILE_LIMIT:
            skipped.append(name)
            continue
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, dest)
        copied.append(name)
    return copied, skipped


def copy_tree(source, target):
    shutil.copytree(source, target, symlinks=True, ignore=shutil.ignore_patterns("__pycache__"))


def describe_repo(repo, name, staging, is_core=False):
    """Record a git repo and save whatever isn't safe on a remote."""
    entry = {"name": name, "path": str(repo), "repository": "", "branch": "", "commit": "",
             "commit_date": "", "status": "", "saved": []}
    source_dir = staging / "source"

    if not (repo / ".git").exists():
        entry["status"] = "not a git repository"
        if not is_core:
            copy_tree(repo, source_dir / "local-modules" / name)
            entry["saved"].append(f"local-modules/{name}/")
        return entry

    remotes = git_out(repo, "remote").split()
    remote = "origin" if "origin" in remotes else (remotes[0] if remotes else "")
    entry["repository"] = strip_credentials(git_out(repo, "remote", "get-url", remote)) if remote else ""
    entry["branch"] = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD")
    entry["commit"] = git_out(repo, "rev-parse", "HEAD")
    entry["commit_date"] = git_out(repo, "log", "-1", "--format=%cs")

    unpushed = 0
    if remote:
        count = git_out(repo, "rev-list", "--count", "HEAD", "--not", "--remotes")
        unpushed = int(count) if count.isdigit() else 0
    changes = git_out(repo, "status", "--porcelain")
    problems = []

    if not remote or (unpushed and not is_core):
        # Can't be cloned back as it is: keep the whole module, history included
        problems.append("no remote" if not remote else f"{unpushed} unpushed commit(s)")
        if is_core:
            entry["status"] = "no remote"
            return entry
        copy_tree(repo, source_dir / "local-modules" / name)
        entry["saved"].append(f"local-modules/{name}/")
        entry["status"] = ", ".join(problems) + " (full copy saved)"
        return entry

    if unpushed and is_core:
        patch = source_dir / "patches" / f"{name}-unpushed-commits.patch"
        patch.parent.mkdir(parents=True, exist_ok=True)
        patch.write_text(git_out(repo, "format-patch", "--stdout", "HEAD", "--not", "--remotes") + "\n",
                         encoding="utf-8")
        entry["saved"].append(f"patches/{patch.name}")
        problems.append(f"{unpushed} unpushed commit(s)")

    if any(not line.startswith("??") for line in changes.splitlines()):
        diff = git(repo, "diff", "HEAD", "--binary").stdout
        # Ignoring line endings, is anything left? (Hunks, binary or permission changes)
        real = git(repo, "diff", "HEAD", "--ignore-cr-at-eol").stdout
        if any(line.startswith(("@@", "Binary files", "old mode", "new mode")) for line in real.splitlines()):
            patch = source_dir / "patches" / f"{name}.diff"
            patch.parent.mkdir(parents=True, exist_ok=True)
            patch.write_text(diff, encoding="utf-8")
            entry["saved"].append(f"patches/{patch.name}")
            problems.append("local changes")
        elif diff.strip():
            problems.append("line endings only (nothing saved)")
    if any(line.startswith("??") for line in changes.splitlines()):
        problems.append("untracked files")

    # Untracked files; for modules also ignored ones (e.g. a local .env or generated config)
    copied, skipped = copy_untracked(repo, source_dir / "untracked" / name, include_ignored=not is_core)
    if copied:
        entry["saved"].append(f"untracked/{name}/ ({len(copied)} file(s))")
    if skipped:
        entry["skipped_large_files"] = skipped

    entry["status"] = ", ".join(problems) if problems else "clean"
    return entry


def collect_source(settings, staging):
    info("📦 Recording the core and modules...")
    entries = [describe_repo(settings.source_dir, "core", staging, is_core=True)]
    modules_dir = settings.source_dir / "modules"
    if modules_dir.is_dir():
        for module in sorted(p for p in modules_dir.iterdir() if p.is_dir()):
            entries.append(describe_repo(module, module.name, staging))
    for entry in entries:
        for skipped in entry.get("skipped_large_files", []):
            warn(f"{entry['name']}: skipped large untracked file {skipped}")
    return entries


def write_modules_files(entries, staging):
    source_dir = staging / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "modules.json").write_text(json.dumps(entries, indent=2) + "\n", encoding="utf-8")

    lines = ["# Core and modules", "",
             "| Name | Repository | Branch | Commit | Date | Status |",
             "|---|---|---|---|---|---|"]
    for e in entries:
        lines.append(f"| {e['name']} | {e['repository'] or '-'} | {e['branch'] or '-'} | "
                     f"{e['commit'][:10] or '-'} | {e['commit_date'] or '-'} | {e['status']} |")
    saved = [e for e in entries if e["saved"]]
    if saved:
        lines += ["", "## Saved in this backup", ""]
        for e in saved:
            lines.append(f"- **{e['name']}**: " + ", ".join(e["saved"]))
    (source_dir / "modules.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------------------

def collect_files(settings, staging):
    info("📄 Copying configs, Docker files and custom SQL...")
    notes = []
    if settings.config_dir and settings.config_dir.is_dir():
        copy_tree(settings.config_dir, staging / "config" / "etc")
    else:
        warn(f"Config folder not found: {settings.config_dir}")
        notes.append(f"Config folder not found: {settings.config_dir}")

    if settings.mode == "docker":
        for name in settings.docker_files:
            source = settings.compose_dir / name
            if source.is_file():
                (staging / "docker").mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, staging / "docker" / name)
            else:
                notes.append(f"Docker file not found (skipped): {name}")

    custom_sql = settings.source_dir / "data" / "sql" / "custom"
    if custom_sql.is_dir():
        copy_tree(custom_sql, staging / "sql-custom")
    else:
        notes.append("No data/sql/custom folder found.")

    for path in settings.extra_paths:
        if path is None:
            continue
        target = staging / "extra" / path.name
        if path.is_dir():
            copy_tree(path, target)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        else:
            warn(f"Extra path not found: {path}")
            notes.append(f"Extra path not found: {path}")
    return notes


# --------------------------------------------------------------------------------------
# Summary and restore notes
# --------------------------------------------------------------------------------------

def character_overview(db, settings):
    """Player characters (random bots summarised as one count). Returns markdown lines."""
    prefix = settings.bot_prefix.replace("'", "").upper()
    auth, chars = settings.auth_db, settings.characters_db
    try:
        rows = db.query(
            f"SELECT a.username, c.name, c.level, c.race, c.class, c.money, c.totaltime "
            f"FROM `{chars}`.characters c JOIN `{auth}`.account a ON a.id = c.account "
            f"WHERE UPPER(a.username) NOT LIKE '{prefix}%' ORDER BY a.username, c.level DESC, c.name")
        bots = db.query(
            f"SELECT COUNT(*) FROM `{chars}`.characters c JOIN `{auth}`.account a ON a.id = c.account "
            f"WHERE UPPER(a.username) LIKE '{prefix}%'") if prefix else [["0"]]
    except BackupError as exc:
        return [f"_Character list unavailable: {str(exc).splitlines()[-1]}_"]

    lines = ["| Account | Character | Level | Race | Class | Gold | Played |",
             "|---|---|---|---|---|---|---|"]
    for account, name, level, race, cls, money, played in rows:
        gold = int(money) // 10000 if money.isdigit() else money
        hours = int(played) // 3600 if played.isdigit() else played
        lines.append(f"| {account} | {name} | {level} | {RACES.get(int(race), race)} | "
                     f"{CLASSES.get(int(cls), cls)} | {gold}g | {hours}h |")
    bot_count = bots[0][0] if bots else "0"
    if bot_count != "0":
        lines += ["", f"Plus {bot_count} random bot character(s) on `{settings.bot_prefix}` accounts."]
    return lines


def write_summary(staging, settings, stamp, dumps, world_file, latest_world, entries, notes, characters):
    core = entries[0]
    lines = [f"# {settings.server_name} backup {stamp}", "",
             f"Made by acbackup {VERSION} ({settings.mode} mode).", "",
             "## Databases", "",
             "| Database | File | Size |", "|---|---|---|"]
    for name, path in dumps:
        lines.append(f"| {name} | database/{path.name} | {human_size(path.stat().st_size)} |")
    if world_file:
        lines.append(f"| {settings.world_db} | {world_file} (next to this archive) | world dump |")
    lines += ["", "**World database:** " + (
        f"included in this backup as `{world_file}`." if world_file else
        (f"not in this backup. The newest world dump at the time was `{latest_world}`."
         if latest_world else "not in this backup, and no world dump existed yet."))]
    lines += ["", "## Core", "",
              f"- Repository: {core['repository'] or '-'}",
              f"- Branch: {core['branch'] or '-'}",
              f"- Commit: {core['commit'] or '-'} ({core['commit_date'] or '-'})",
              f"- Status: {core['status']}",
              "", "Modules: see `source/modules.md`.",
              "", "## Characters", ""] + characters
    if notes:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in notes]
    (staging / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_restore(staging, settings, dumps, world_file, latest_world, entries):
    docker = settings.mode == "docker"
    c = settings.db_container
    if docker:
        create = f'docker exec -i {c} mysql -uroot -pYOUR_DB_PASSWORD -e "CREATE DATABASE IF NOT EXISTS \\`NAME\\`"'
        load = f"gunzip < database/NAME.sql.gz | docker exec -i {c} mysql -uroot -pYOUR_DB_PASSWORD NAME"
    else:
        create = 'mysql -uroot -p -e "CREATE DATABASE IF NOT EXISTS \\`NAME\\`"'
        load = "gunzip < database/NAME.sql.gz | mysql -uroot -p NAME"

    clone_lines = []
    for e in entries[1:]:
        if e["repository"] and "full copy" not in e["status"]:
            branch = f"-b {e['branch']} " if e["branch"] and e["branch"] != "HEAD" else ""
            clone_lines.append(f"git clone {branch}{e['repository']} modules/{e['name']}")
    local = [e["name"] for e in entries[1:] if "full copy" in e["status"] or e["status"] == "not a git repository"]
    core = entries[0]

    world_text = (f"`{world_file}`, saved next to this archive" if world_file else
                  (f"not in this backup; the newest one was `{latest_world}`" if latest_world else "not available"))

    lines = [
        "# Restoring this backup", "",
        "These are notes to work through, not a script. Take your time and read each step first.", "",
        "## What goes together", "",
        f"- `{settings.auth_db}` and `{settings.characters_db}` belong together: characters point at account IDs.",
        "- The playerbots database (if any) goes with the characters database.",
        f"- The world database ({world_text}) can also be left out: a fresh build creates it, and",
        "  `data/sql/custom` plus the modules' SQL put your changes back.",
        "- Restoring onto newer code is fine: on start-up the database updater applies any newer updates.", "",
        "## 1. Code", "",
        "```",
        f"git clone -b {core['branch']} {core['repository']} {settings.source_dir.name}" if core["repository"]
        else "# The core had no remote; see source/modules.md",
        f"cd {settings.source_dir.name}",
    ] + clone_lines + ["```", ""]
    if local:
        lines += ["Copy these from `source/local-modules/` into `modules/`: " + ", ".join(local) + ".", ""]
    lines += [
        "If `source/patches/` has files, those are local changes that weren't committed; apply them with",
        "`git apply <file>` in the matching repository. `source/untracked/` holds files git didn't track.", "",
        "## 2. Files", "",
        f"- `config/etc/` → `{settings.config_dir}`",
        "- `sql-custom/` → `data/sql/custom/`",
    ]
    if docker:
        lines.append(f"- `docker/` → `{settings.compose_dir}` (docker-compose files and .env)")
    lines += ["- `extra/` → wherever those files came from", "",
              "## 3. Build and create the databases", "",
              "Build as usual and start the server once so it creates its databases, then stop the worldserver",
              "(and authserver) again, leaving only the database running.", "",
              "## 4. Load the databases", "",
              "For each database you want back (replace NAME):", "", "```", create, load, "```", "",
              "In this backup: " + ", ".join(f"`{name}`" for name, _ in dumps) + ".", "",
              "## 5. Start", "",
              "Start the server; the updater brings everything up to date. Log in and check your characters.", ""]
    (staging / "RESTORE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------------------
# Destination and retention
# --------------------------------------------------------------------------------------

def check_destination(settings):
    dest = settings.destination
    if not dest.is_dir():
        raise BackupError(f"The destination {dest} doesn't exist or isn't reachable. "
                          "Check the drive is connected (and mounted, under WSL), then create the folder once.")
    probe = dest / f".acbackup-write-test-{os.getpid()}"
    try:
        probe.write_text("ok")
        probe.unlink()
    except OSError as exc:
        raise BackupError(f"Can't write to {dest}: {exc}")
    try:
        if settings.source_dir.exists() and os.stat(dest).st_dev == os.stat(settings.source_dir).st_dev:
            warn("The destination is on the same drive as the server. If that drive fails, the backups go with it.")
    except OSError:
        pass


def backup_pattern(settings, world):
    suffix = r"_world\.sql\.gz" if world else r"\.tar\.gz"
    return re.compile(rf"^{re.escape(settings.server_name)}_\d{{4}}-\d{{2}}-\d{{2}}_\d{{6}}{suffix}$")


def existing_backups(settings, world):
    pattern = backup_pattern(settings, world)
    return sorted(p for p in settings.destination.iterdir() if pattern.match(p.name))


def copy_to_destination(source, settings):
    final = settings.destination / source.name
    partial = settings.destination / (source.name + ".partial")
    shutil.copyfile(source, partial)
    if partial.stat().st_size != source.stat().st_size:
        partial.unlink()
        raise BackupError(f"Copying {source.name} to the destination came out the wrong size.")
    os.replace(partial, final)
    return final


def prune(settings):
    removed = []
    for world, keep in ((False, settings.keep_backups), (True, settings.keep_world)):
        backups = existing_backups(settings, world)
        for old in backups[:-keep] if len(backups) > keep else []:
            old.unlink()
            removed.append(old.name)
    for leftover in settings.destination.glob(f"{settings.server_name}_*.partial"):
        try:
            leftover.unlink()
        except OSError:
            pass
    return removed


# --------------------------------------------------------------------------------------
# Main flow
# --------------------------------------------------------------------------------------

def ask_choice():
    try:
        answer = input("💾 Make a backup? [y/N/full] (full also backs up the world database) ").strip().lower()
    except EOFError:
        answer = ""
    if answer in ("y", "yes"):
        return "normal"
    if answer in ("f", "full"):
        return "full"
    return None


def make_backup(settings, full):
    check_destination(settings)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    base_name = f"{settings.server_name}_{stamp}"

    work_root = Path(tempfile.mkdtemp(prefix="acbackup-", dir=str(settings.temp_dir) if settings.temp_dir else None))
    try:
        copied, removed = build_backup(settings, full, work_root, base_name, stamp)
    finally:
        shutil.rmtree(work_root, ignore_errors=True)

    info(LINE)
    for path in copied:
        info(f"✅ Saved {path.name} ({human_size(path.stat().st_size)})")
    for name in removed:
        info(f"🧹 Removed old backup {name}")
    info(LINE)


def build_backup(settings, full, work_root, base_name, stamp):
    staging = work_root / base_name
    (staging / "database").mkdir(parents=True)
    db = Database(settings, work_root)
    try:
        db.start()
        if db.worldserver_running():
            warn("The worldserver is running. Anything since its last save may be missing; "
                 "log out or type .saveall in the worldserver console first for a fully current backup.")

        databases = [d for d in db.list_databases() if d not in settings.skip_dbs]
        dumps, world_dump = [], None
        for name in databases:
            if name == settings.world_db:
                if not full:
                    continue
                info(f"🗄️  Dumping {name} (world, saved as its own file)...")
                world_dump = work_root / f"{base_name}_world.sql.gz"
                db.dump(name, world_dump)
                continue
            info(f"🗄️  Dumping {name}...")
            target = staging / "database" / f"{name}.sql.gz"
            db.dump(name, target)
            dumps.append((name, target))
        if full and world_dump is None:
            warn(f"No database called {settings.world_db} was found, so no world dump was made.")
        if settings.characters_db not in databases:
            warn(f"No database called {settings.characters_db} was found. Check CharactersDatabase in backup.conf.")

        characters = character_overview(db, settings)
    finally:
        db.stop()

    entries = collect_source(settings, staging)
    write_modules_files(entries, staging)
    notes = collect_files(settings, staging)

    world_name = world_dump.name if world_dump else None
    previous_world = existing_backups(settings, world=True)
    latest_world = previous_world[-1].name if previous_world else None
    write_summary(staging, settings, stamp, dumps, world_name, latest_world, entries, notes, characters)
    write_restore(staging, settings, dumps, world_name, latest_world, entries)

    info("🗜️  Packing the backup...")
    archive = work_root / f"{base_name}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(staging, arcname=base_name)
    verify_gzip(archive)

    # World dump first, so a finished archive never points at a world dump that didn't arrive
    info(f"📤 Copying to {settings.destination}...")
    copied = []
    if world_dump:
        copied.append(copy_to_destination(world_dump, settings))
    copied.insert(0, copy_to_destination(archive, settings))

    return copied, prune(settings)


def main():
    parser = argparse.ArgumentParser(description="Back up an AzerothCore server.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="path to backup.conf")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--yes", action="store_true", help="make a normal backup without asking")
    group.add_argument("--full", action="store_true", help="make a backup including the world database, without asking")
    parser.add_argument("--version", action="version", version=f"acbackup {VERSION}")
    args = parser.parse_args()

    info(LINE)
    info(f"💾 AzerothCore Backup {VERSION}")
    info(LINE)
    try:
        settings = Settings(args.config)
        choice = "full" if args.full else "normal" if args.yes else ask_choice()
        if choice is None:
            info("👍 No backup made.")
            return 0
        make_backup(settings, full=(choice == "full"))
        return 0
    except (BackupError, OSError) as exc:
        print(f"❌ Backup failed: {exc}", file=sys.stderr)
        print("   Older backups were left untouched.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n❌ Backup stopped. Older backups were left untouched.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
