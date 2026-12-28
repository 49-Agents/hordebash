from __future__ import annotations

import ast
import http.client
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FLEET_DIR = ROOT / "hordebash" / "fleet"
FORBIDDEN_EXACT = ("hordebash.store", "hordebash.cli", "hordebash.tmux", "hordebash.delivery")
FORBIDDEN_TOP_PREFIXES = ("factory",)


def free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def snapshot_files(root: Path) -> dict[str, tuple[bytes, int]]:
    snap: dict[str, tuple[bytes, int]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            snap[str(path.relative_to(root))] = (
                path.read_bytes(),
                path.stat().st_mtime_ns,
            )
    return snap


def snapshot_dirs(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_dir()}


class ServeIsolationTests(unittest.TestCase):
    def test_serve_touches_no_legacy_markers_and_only_fleet_dir_gains_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            state_dir = home / ".hordebash"
            state_dir.mkdir(parents=True)
            legacy_state = state_dir / "state.sqlite3"
            legacy_state.write_bytes(b"LEGACY-STATE-MARKER: do not touch\n" * 3)
            local_config = state_dir / "local.json"
            local_config.write_bytes(b'{"marker": "local-config: do not touch"}\n')
            for path in (legacy_state, local_config):
                os.utime(path, (1_600_000_000, 1_600_000_000))

            before_files = snapshot_files(home)
            before_dirs = snapshot_dirs(home)
            before_state = (
                legacy_state.read_bytes(),
                legacy_state.stat().st_mtime_ns,
            )
            before_local = (
                local_config.read_bytes(),
                local_config.stat().st_mtime_ns,
            )

            port = free_port()
            env = dict(os.environ)
            env.update(
                {
                    "HOME": str(home),
                    "HORDEBASH_STATE": str(legacy_state),
                    "HORDEBASH_LOCAL_CONFIG": str(local_config),
                    "PYTHONPATH": str(ROOT),
                }
            )
            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "hordebash.fleet", "serve", "--no-supervisor", "--port", str(port)],
                cwd=ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 20
                ready = False
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        out, err = proc.communicate()
                        self.fail(
                            f"server exited early ({proc.returncode}): {out}\n{err}"
                        )
                    try:
                        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                        conn.request("GET", "/")
                        response = conn.getresponse()
                        response.read()
                        conn.close()
                        if response.status == 404:
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.05)
                self.assertTrue(ready, "server did not become ready")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None and not stream.closed:
                        stream.close()

            after_files = snapshot_files(home)
            after_dirs = snapshot_dirs(home)

            self.assertEqual(
                (legacy_state.read_bytes(), legacy_state.stat().st_mtime_ns),
                before_state,
            )
            self.assertEqual(
                (local_config.read_bytes(), local_config.stat().st_mtime_ns),
                before_local,
            )

            for rel, value in before_files.items():
                self.assertIn(rel, after_files, f"pre-existing file disappeared: {rel}")
                self.assertEqual(after_files[rel], value, f"pre-existing file changed: {rel}")

            fleet_prefix = os.path.join(".hordebash", "fleet")
            new_files = sorted(set(after_files) - set(before_files))
            self.assertTrue(new_files, "fleet store was not created")
            for rel in new_files:
                self.assertTrue(
                    rel == fleet_prefix or rel.startswith(fleet_prefix + os.sep),
                    f"file outside the fleet directory was created: {rel}",
                )
            new_dirs = after_dirs - before_dirs
            for rel in new_dirs:
                self.assertTrue(
                    rel == fleet_prefix or rel.startswith(fleet_prefix + os.sep),
                    f"directory outside the fleet directory was created: {rel}",
                )

            fleet_dir = state_dir / "fleet"
            db_path = fleet_dir / "fleet.sqlite3"
            self.assertTrue(db_path.exists())
            self.assertEqual(stat.S_IMODE(os.stat(fleet_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(db_path).st_mode), 0o600)
            self.assertTrue((fleet_dir / "fleet.sqlite3.lock").exists())

            conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
            try:
                meta = dict(
                    conn.execute("SELECT key, value FROM fleet_meta").fetchall()
                )
            finally:
                conn.close()
            self.assertEqual(meta.get("signature"), "hordebash-fleet")
            self.assertEqual(meta.get("schema_version"), "1")
            self.assertTrue(meta.get("installation_id"))


def _import_targets(source: str, path: Path) -> set[str]:
    """Resolve every imported module name in a fleet source file."""
    tree = ast.parse(source, filename=str(path))
    package_parts = ["hordebash", "fleet"]
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                targets.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                keep = len(package_parts) - (node.level - 1)
                base_parts = package_parts[: max(keep, 0)]
                module = ".".join(base_parts + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            targets.add(module)
            for alias in node.names:
                if alias.name != "*":
                    targets.add(f"{module}.{alias.name}" if module else alias.name)
        elif isinstance(node, ast.Call):
            fn = node.func
            is_import_call = isinstance(fn, ast.Name) and fn.id == "__import__"
            is_import_module = (
                isinstance(fn, ast.Attribute)
                and fn.attr == "import_module"
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "importlib"
            )
            if (is_import_call or is_import_module) and node.args:
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    targets.add(first.value)
    return targets


class ImportGraphTests(unittest.TestCase):
    def test_fleet_sources_have_no_forbidden_imports(self):
        files = sorted(FLEET_DIR.glob("*.py"))
        names = {path.name for path in files}
        self.assertTrue(
            {"__init__.py", "__main__.py", "store.py", "server.py"} <= names
        )
        forbidden_found: list[str] = []
        for path in files:
            source = path.read_text(encoding="utf-8")
            for target in sorted(_import_targets(source, path)):
                parts = target.split(".")
                if parts[0].startswith(FORBIDDEN_TOP_PREFIXES):
                    forbidden_found.append(f"{path.name}: {target}")
                elif any(
                    target == exact or target.startswith(exact + ".")
                    for exact in FORBIDDEN_EXACT
                ):
                    forbidden_found.append(f"{path.name}: {target}")
        self.assertEqual(forbidden_found, [])

    def test_fleet_sources_import_only_stdlib_mcp_or_themselves(self):
        allowed_top = set(sys.stdlib_module_names) | {"mcp"}
        unexpected: list[str] = []
        for path in sorted(FLEET_DIR.glob("*.py")):
            source = path.read_text(encoding="utf-8")
            for target in sorted(_import_targets(source, path)):
                top = target.split(".")[0]
                if top == "hordebash" or top in allowed_top:
                    continue
                unexpected.append(f"{path.name}: {target}")
        self.assertEqual(unexpected, [])


if __name__ == "__main__":
    unittest.main()
