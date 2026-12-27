#!/usr/bin/env python3
"""Production entrypoint tests. Only exact, labelled disposable Docker resources."""
from __future__ import annotations

import fcntl
import hashlib
import http.client
import http.server
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import tarfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import uuid

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "test"))
from release_targets import LINUX_ARM64, LINUX_X64, host_target, linux_arch, payload_name  # noqa: E402

PINS = dict(line.split("=", 1) for line in (REPO / "toolchains.env").read_text().splitlines()
            if line and not line.startswith("#"))
IMAGE = PINS["DEVKIT_NODE_IMAGE"]
NODE_VERSION = PINS["DEVKIT_NODE_VERSION"]
LABEL = "io.docouno.devkit.invocation"
RUNTIME_SOURCE = REPO / "runtime"
ENGINE = Path(os.environ.get("DEVKIT_TEST_ENGINE", REPO / ".artifacts/author/target" / host_target() / "debug/devkit")).resolve()
PNPM_BIN = None
CACHE_OVERRIDE = None
FIXTURE = Path(os.environ.get("DEVKIT_TEST_FIXTURE", ENGINE.parent / "examples/runtime_fixture")).resolve()


def env():
    result = dict(os.environ)
    for key in list(result):
        if key.startswith(("COMPOSE_", "DEVKIT_", "PNPM_", "pnpm_")) or key in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL"):
            result.pop(key)
    result["DEVKIT_ENGINE_PATH"] = str(ENGINE)
    if PNPM_BIN is not None:
        result["DEVKIT_PNPM_BIN_OVERRIDE"] = str(PNPM_BIN)
    if CACHE_OVERRIDE is not None:
        result["DEVKIT_CACHE_DIR"] = str(CACHE_OVERRIDE)
    return result


def run(*args, check=True, timeout=35, **kwargs):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                                env=kwargs.pop("env", env()), **kwargs)
    except subprocess.TimeoutExpired as error:
        raise AssertionError(f"{args!r}: timed out after {timeout}s\n{error.stdout!r}\n{error.stderr!r}") from error
    if check and result.returncode:
        raise AssertionError(f"{args!r}: {result.returncode}\n{result.stdout}\n{result.stderr}")
    return result


def selected_engine_version():
    metadata = json.loads(run(str(ENGINE), "version", "--json", timeout=10).stdout)
    result = metadata.get("result") if isinstance(metadata, dict) else None
    version = result.get("version") if isinstance(result, dict) else None
    if not (isinstance(metadata, dict)
            and type(metadata.get("schemaVersion")) is int and metadata["schemaVersion"] == 1
            and metadata.get("ok") is True and metadata.get("command") == "version"
            and isinstance(version, str) and len(version) <= 128
            and re.fullmatch(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?", version)
            and not any(re.fullmatch(r"0\d+", part) for part in version.split("+", 1)[0].partition("-")[2].split("."))):
        raise AssertionError("Selected runtime engine returned invalid version metadata")
    return version


VERSION = selected_engine_version()


def setUpModule():
    global PNPM_BIN
    PNPM_BIN = Path(subprocess.check_output([str(ENGINE), "internal", "ensure-pnpm", "--pin-file", str(REPO / "toolchains.env")], env=env(), text=True).strip())


def container(name):
    result = run("docker", "container", "inspect", name, check=False)
    return json.loads(result.stdout)[0] if result.returncode == 0 else None


def wait_until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("bounded readiness condition not met")


class DelayedInspectionCreate:
    """Fault injection: daemon completion can outlive a cancelled CLI request."""

    def __init__(self, path, stalled_query=None, project=None, external=None, creator="inspection"):
        self.path = path
        host = os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")
        if not host.startswith("unix://"):
            raise AssertionError("The delayed-create fixture requires a local Unix Docker socket")
        self.socket = host.removeprefix("unix://")
        self.accepted = threading.Event()
        self.release = threading.Event()
        self.completed = threading.Event()
        self.record = {}
        self.stalled_query = stalled_query
        self.project = project
        self.external = external
        self.image_read = False
        self.creator = creator
        self.armed = threading.Event()
        self.armed.set()
        fixture = self

        class Connection(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(20)
                self.sock.connect(fixture.socket)

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                self.forward()

            do_POST = do_HEAD = do_DELETE = do_GET

            def forward(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length > 1024 * 1024:
                    raise AssertionError("Oversized fixture request")
                body = self.rfile.read(length) if length else None
                if self.headers.get("Transfer-Encoding") == "chunked":
                    chunks = []
                    total = 0
                    while True:
                        size = int(self.rfile.readline().split(b";")[0], 16)
                        if not size:
                            self.rfile.readline()
                            break
                        total += size
                        if total > 1024 * 1024:
                            raise AssertionError("Oversized chunked fixture request")
                        chunks.append(self.rfile.read(size))
                        self.rfile.read(2)
                    body = b"".join(chunks)
                parsed = urllib.parse.urlsplit(self.path)
                create = (self.command == "POST"
                           and self.path.split("?", 1)[0].endswith("/containers/create")
                           and ('"io.docouno.devkit.' + ("stand-owner" if fixture.creator == "main" else "inspection") + '"').encode() in (body or b""))
                image = self.command == "GET" and "/images/sha256:" in parsed.path and parsed.path.endswith("/json")
                if fixture.stalled_query == "image":
                    delayed = image
                elif fixture.stalled_query == "external":
                    delayed = self.command == "GET" and parsed.path.endswith("/containers/" + fixture.external + "/json")
                elif fixture.stalled_query == "retained":
                    filters = urllib.parse.parse_qs(parsed.query).get("filters", [""])[0]
                    delayed = (self.command == "GET" and parsed.path.endswith("/containers/json")
                               and fixture.image_read and "com.docker.compose.project=" + fixture.project in filters)
                else:
                    delayed = create
                delayed = delayed and fixture.armed.is_set() and not fixture.accepted.is_set()
                if create and (delayed or "labels" not in fixture.record):
                    payload = json.loads(body)
                    fixture.record.update(labels=payload["Labels"])
                if delayed:
                    fixture.record.update(path=self.path)
                    fixture.accepted.set()
                    if not fixture.release.wait(20):
                        raise AssertionError("Delayed create was never released")
                connection = Connection("localhost")
                headers = {key: value for key, value in self.headers.items()
                           if key.lower() not in ("host", "connection", "transfer-encoding", "content-length")}
                connection.request(self.command, self.path, body=body, headers=headers)
                response = connection.getresponse()
                data = response.read(2 * 1024 * 1024 + 1)
                if len(data) > 2 * 1024 * 1024:
                    raise AssertionError("Oversized fixture response")
                connection.close()
                if image:
                    fixture.image_read = True
                if delayed:
                    fixture.record.update(status=response.status)
                    if create:
                        fixture.record.update(reply=json.loads(data))
                    fixture.completed.set()
                try:
                    self.send_response(response.status)
                    for key, value in response.getheaders():
                        if key.lower() not in ("transfer-encoding", "content-length", "connection"):
                            self.send_header(key, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if self.command != "HEAD":
                        self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(str(path), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.release.set()
        try:
            if self.accepted.is_set() and not self.completed.wait(20):
                raise AssertionError("A delayed daemon request is still running")
        finally:
            self.server.shutdown()
            self.server.server_close()
            self.thread.join(timeout=5)
            self.path.unlink(missing_ok=True)


def fixture_tool(root, script):
    """Use the real compiled project helpers, without host Node or a fake admission oracle."""
    token = uuid.uuid4().hex
    name = "devkit-runtime-fixture-" + token
    return run(str(ENGINE), "internal", "guard", name, token, "--",
               "docker", "run", "--pull", "never", "--rm", "--init", "--name", name,
               "--label", f"{LABEL}={token}", "--network", "none",
               "--user", f"{os.getuid()}:{os.getgid()}",
               "--volume", f"{root}:/fixture:z",
               "--volume", f"{PNPM_BIN}:/devkit/bin/pnpm:ro,z",
               "--env", "PATH=/devkit/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
               "--env", "XDG_CACHE_HOME=/tmp/pnpm-cache", "--env", "PNPM_CONFIG_STORE_DIR=/tmp/pnpm-store",
               "--workdir", "/fixture", "--env", "npm_config_cache=/tmp/npm-cache",
               "--env", "npm_config_userconfig=/dev/null", IMAGE,
               "node", "--input-type=module", "-e", script, timeout=35)


def write_fixture_pnpm(runtime):
    pins = {key: value for key, value in PINS.items() if key.startswith("DEVKIT_PNPM_")}
    (runtime / "pnpm.env").write_text("".join(f"{key}={value}\n" for key, value in pins.items()))


def write_fixture_runtime(root):
    runtime = root / ".devkit/runtime"
    shutil.copytree(RUNTIME_SOURCE, runtime)
    shutil.copy2(REPO / "LICENSE", runtime / "LICENSE")
    (runtime / "toolchains.env").write_text(
        f"DEVKIT_VERSION={VERSION}\nDEVKIT_NODE_IMAGE={IMAGE}\nDEVKIT_NODE_VERSION={NODE_VERSION}\n"
        f"DEVKIT_RUST_VERSION={PINS['DEVKIT_RUST_VERSION']}\n"
        f"DEVKIT_RUST_RECIPE_HASH={hashlib.sha256((runtime / 'rust.Dockerfile').read_bytes()).hexdigest()}\n")
    write_fixture_pnpm(runtime)
    (root / "Makefile").write_text("include .devkit/runtime/devkit.mk\n")


def write_fixture(root, apps=("main",), packages=(), package_profiles=None):
    write_fixture_runtime(root)
    for area, app in [("apps", name) for name in apps] + [("packages", name) for name in packages]:
        path = root / area / app
        path.mkdir(parents=True)
        package = {"name": f"devkit-test-{app}", "version": "1.0.0", "private": True,
                   "scripts": {name: f"node gate.cjs {name}" for name in ("check", "fix", "test", "build", "dev")
                               if name != "dev" or area == "apps"}}
        if area == "packages":
            package["exports"] = {".": "./dist/index.js", "./package.json": "./package.json"}
        (path / "package.json").write_text(json.dumps(package) + "\n")
        (path / "untracked.txt").write_text("untracked source\n")
        (path / "gate.cjs").write_text("const expectedNode = " + json.dumps(NODE_VERSION) + ";\n" + r'''
const fs = require('node:fs');
const path = require('node:path');
if (process.versions.node !== expectedNode) throw Error('wrong pinned Node');
if (process.env.DEVKIT_TEST_SECRET) throw Error('host secret leaked');
if (fs.existsSync('/var/run/docker.sock')) throw Error('Docker socket leaked');
if (!/^\/workspace\/(apps|packages)\//.test(process.cwd())) throw Error('wrong component cwd');
const action = process.argv[2];
if (action === 'fix') fs.writeFileSync('untracked.txt', 'explicit fix\n');
else {
  let blocked = false;
  try { fs.writeFileSync('untracked.txt', 'ILLEGAL'); }
  catch (error) { if (['EROFS', 'EACCES'].includes(error.code)) blocked = true; else throw error; }
  if (!blocked) throw Error('source is writable');
}
fs.mkdirSync('dist', {recursive:true});
fs.writeFileSync('dist/result', action);
fs.writeFileSync('dist/index.js', 'module.exports = true;\n');
fs.writeFileSync('node_modules/task-output', action);
if (fs.existsSync('FAIL')) {
  console.error('FAIL ' + path.basename(process.cwd()) + ' ' + action);
  process.exit(42);
}
console.log('GATE ' + path.basename(process.cwd()) + ' ' + action);
if (fs.existsSync('SLOW')) {
  require('node:child_process').spawn(process.execPath, ['-e', 'setTimeout(()=>{},25000)'], {stdio:'ignore'});
  console.log('READY');
  setTimeout(()=>{},25000);
}
''')
    accept_runtime(root, native=True, package_profiles=package_profiles)


def configure_library_gate(directory, *, private):
    manifest = directory / "package.json"
    package = json.loads(manifest.read_text())
    package.update(private=private, files=["dist"])
    # Packaging mounts dist read-only, unlike gate.cjs which writes build outputs.
    package["scripts"]["package"] = "node gate-pack.cjs"
    manifest.write_text(json.dumps(package) + "\n")
    (directory / "gate-pack.cjs").write_text("""
const fs = require('node:fs');
const name = require('node:path').basename(process.cwd());
fs.copyFileSync('dist/index.js', 'release/' + name + '.tgz');
console.log('GATE ' + name + ' package');
""")


def gate_events(result):
    return [line.removeprefix("GATE ") for line in result.stdout.splitlines() if line.startswith("GATE ")]


def seal_runtime(root):
    """Accept known fixture bytes; the same native engine verifies admission."""
    runtime = root / ".devkit/runtime"
    # The other target is present in frozen sets. A source-only fixture owns
    # just its native binary and never pretends that binary works on both CPUs.
    engine_pins = {}
    arms = []
    for triple, selector in ((LINUX_X64, "Linux:x86_64"), (LINUX_ARM64, "Linux:aarch64|Linux:arm64")):
        path = ENGINE if triple == host_target() else ENGINE.parent / payload_name(triple)
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "0" * 64
        engine_pins[triple] = digest
        arms.append(f"{selector}) target={triple}; sha256={digest}; payload={payload_name(triple)} ;;")
    loader = runtime / "devkit.sh"
    source = loader.read_text()
    if "@@DEVKIT_MODE@@" in source:
        for key, value in {"@@DEVKIT_MODE@@": "project", "@@DEVKIT_VERSION@@": VERSION,
                           "# @@DEVKIT_ENGINE_PINS@@": "\n".join(arms)}.items():
            assert source.count(key) == 1
            source = source.replace(key, value)
        loader.write_text(source)
    pins = runtime / "toolchains.env"
    source = pins.read_text()
    if "DEVKIT_ENGINE_SHA256=" not in source:
        selected = {"DEVKIT_ENGINE_SHA256": engine_pins[LINUX_X64], "DEVKIT_ENGINE_TARGET": LINUX_X64,
                    "DEVKIT_ENGINE_TARGETS": ",".join(engine_pins)}
        for triple, digest in engine_pins.items():
            selected["DEVKIT_ENGINE_SHA256_" + triple.upper().replace("-", "_")] = digest
        pins.write_text(source + "".join(f"{name}={value}\n" for name, value in selected.items()))
    def identity(path):
        return {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "mode": path.stat().st_mode & 0o777}
    managed = {str(path.relative_to(root)): identity(path)
               for path in sorted((root / ".devkit/runtime").rglob("*")) if path.is_file()}
    state_path = root / ".devkit/manifest.json"
    state = json.loads(state_path.read_text())
    release_identity = hashlib.sha256(json.dumps(managed, sort_keys=True).encode()).hexdigest()
    projection = root / ".devkit/project.mk"
    rules, token, _ = projection.read_bytes().partition(b"DEVKIT_EXPECTED_PLAN := ")
    if token:
        plan = hashlib.sha256(release_identity.encode() + b"\n" + rules).hexdigest().encode()
        projection.write_bytes(rules + token + plan + b"\n")
    for name in ("project.mk", "compose.apps.yaml", "tooling-profiles.json"):
        managed[".devkit/" + name] = identity(root / ".devkit" / name)
    if any(info["toolchain"] == "rust" for info in state["components"].values()):
        managed["rust-toolchain.toml"] = identity(root / "rust-toolchain.toml")
    checksum = root / ".devkit/runtime.sha256"
    checksum.write_text("".join(f"{value['sha256']}  {name}\n" for name, value in sorted(managed.items())))
    managed[str(checksum.relative_to(root))] = identity(checksum)
    state.update({"releaseIdentity": release_identity,
                  "managed": managed})
    state_path.write_text(json.dumps(state) + "\n")


def select_fixture_runtime(runtime, electron):
    for relative in ("desktop.Dockerfile", "desktop-seccomp.json", "licenses/Apache-2.0.txt",
                     "licenses/moby-profiles.NOTICE"):
        path = runtime / relative
        if electron:
            path.parent.mkdir(exist_ok=True)
            shutil.copy2(RUNTIME_SOURCE / relative, path)
        else:
            path.unlink(missing_ok=True)
    if not electron and (runtime / "licenses").exists():
        (runtime / "licenses").rmdir()
    pins = runtime / "toolchains.env"
    lines = [line for line in pins.read_text().splitlines(keepends=True)
             if not line.startswith("DEVKIT_DESKTOP_RECIPE_HASH=")]
    if electron:
        recipe = hashlib.sha256((runtime / "desktop.Dockerfile").read_bytes()).hexdigest()
        lines.append(f"DEVKIT_DESKTOP_RECIPE_HASH={recipe}\n")
    pins.write_text("".join(lines))


def accept_runtime(root, native=False, package_profiles=None):
    package_profiles = package_profiles or {}
    state_path = root / ".devkit/manifest.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {
        "schemaVersion": 2, "version": VERSION, "generation": str(uuid.uuid4()), "packageMode": "registry", "releaseIdentity": "0"*64, "managed": {}}
    previous = state.get("components", {})
    components = {}
    for area in ("apps", "packages"):
        if not (root / area).exists():
            continue
        for path in sorted((root / area).iterdir()):
            if not path.is_dir():
                continue
            rust = (path / "Cargo.toml").exists()
            if not rust and not (path / "package.json").exists():
                continue
            name = area + "/" + path.name
            role = "app" if area == "apps" else "library"
            default_profile = "node" if role == "app" else previous.get(name, {}).get("toolingProfile", "react-library")
            profile = "rust" if rust else package_profiles.get(name, default_profile)
            default_template = "rust-api" if rust else "node-api" if role == "app" else (
                profile if profile in ("ts-library", "react-ui") else "react-client")
            components[name] = {"role": role, "toolchain": "rust" if rust else "node",
                "toolingProfile": profile, "origin": {"template": default_template, "version": VERSION},
                "toolDependencies": {}, "dependencies": [], **previous.get(name, {})}
            components[name].update({"role": role, "toolchain": "rust" if rust else "node", "toolingProfile": profile})
            if role == "app":
                development = components[name].setdefault("development", {"owner": "project", "service": path.name})
                development["kind"] = "desktop" if profile == "electron" else "compose"
    state["components"] = components
    state_path.write_text(json.dumps(state) + "\n")
    # Pinned pnpm selects fixture resolutions; the Rust helper renders production projections.
    nodes = sorted(name for name, c in components.items() if c["toolchain"] == "node")
    if native:
        if nodes:
            root_file = root / "package.json"
            manifest = json.loads(root_file.read_text()) if root_file.exists() else {"name":"runtime-fixture","version":"1.0.0","private":True}
            manifest.pop("workspaces", None)
            root_file.write_text(json.dumps(manifest)+"\n")
            workspace = {"packages": nodes, "nodeLinker": "isolated", "packageImportMethod": "hardlink", "verifyDepsBeforeRun": False}
            (root / "pnpm-workspace.yaml").write_text(json.dumps(workspace)+"\n")
            (root / "package-lock.json").unlink(missing_ok=True)
            for name in nodes:
                for filename in ("package-lock.json", "pnpm-lock.yaml"):
                    (root / name / filename).unlink(missing_ok=True)
            fixture_tool(root, "import {spawnSync} from 'node:child_process';const r=spawnSync('pnpm',['install','--lockfile-only','--fix-lockfile','--ignore-scripts','--offline','--trust-lockfile','--config.strict-peer-dependencies=true'],{stdio:'inherit'});process.exit(r.status??1)")
        else:
            for filename in ("package.json", "package-lock.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"):
                (root / filename).unlink(missing_ok=True)
    select_fixture_runtime(root / ".devkit/runtime", any(c["toolingProfile"] == "electron" for c in components.values()))
    run(str(FIXTURE), str(root))
    seal_runtime(root)


def install_rust_workspace(root, component):
    for name in ("Cargo.lock", "rustfmt.toml", "rust-toolchain.toml"):
        (root / component / name).rename(root / name)
    (root / "Cargo.toml").write_text(
        f'[workspace]\nresolver = "3"\nmembers = ["{component}"]\n')


def write_rust_fixture(root):
    write_fixture_runtime(root)
    shutil.copytree(REPO / "templates/rust-api", root / "apps/api", ignore=shutil.ignore_patterns("target"))
    install_rust_workspace(root, "apps/api")
    accept_runtime(root, native=True)
    return hashlib.sha256((root / ".devkit/runtime/rust.Dockerfile").read_bytes()).hexdigest()


class EngineVersionAdmissionTests(unittest.TestCase):
    def test_make_preserves_literal_inputs_before_projection_probe(self):
        with tempfile.TemporaryDirectory(prefix="devkit-make-literal-") as temporary:
            root = Path(temporary) / "project"
            write_rust_fixture(root)
            loader = Path(temporary) / "argv.sh"
            loader.write_text('#!/bin/sh\nprintf "%s\\n" "$DEVKIT_EXEC_COMMAND"\n')
            make = ["make", "--no-print-directory", "-C", str(root)]
            value = "echo '$(warning literal-argument-was-expanded)' '$VAR'"
            for alias in ("command", "cmd"):
                output = run(*make, "exec", f"{alias}={value}", f"devkit_loader={loader}")
                self.assertEqual(output.stdout.strip(), value)
                self.assertEqual(output.stderr, "")

    def test_setup_dispatches_apps_named_like_workspace_targets(self):
        with tempfile.TemporaryDirectory(prefix="devkit-setup-names-") as temporary:
            root = Path(temporary) / "project"
            write_fixture(root, ("node-workspace",))
            shutil.copytree(REPO / "templates/rust-api", root / "apps/rust-workspace")
            install_rust_workspace(root, "apps/rust-workspace")
            accept_runtime(root)
            loader = Path(temporary) / "trace-setup.sh"
            loader.write_text('printf "%s %s\\n" "$1" "${DEVKIT_TARGET_COMPONENT:-root}"\n')
            make = ["make", "--no-print-directory", "-C", str(root), f"devkit_loader={loader}"]
            for toolchain in ("node", "rust"):
                app = f"{toolchain}-workspace"
                workspace_setup = f"setup-{toolchain} root"
                selected = run(*make, "setup", f"app={app}")
                self.assertEqual(selected.stderr, "")
                self.assertEqual(selected.stdout.splitlines(),
                                 [workspace_setup, f"setup apps/{app}", "snapshot root"])
                standalone = run(*make, f"setup-{app}")
                self.assertEqual(standalone.stderr, "")
                self.assertEqual(standalone.stdout.splitlines(), [workspace_setup])
            aggregate = run(*make, "setup")
            self.assertEqual(aggregate.stderr, "")
            self.assertEqual(aggregate.stdout.splitlines(),
                             ["setup-node root", "setup apps/node-workspace", "setup-rust root",
                              "setup apps/rust-workspace", "snapshot root"])

    def test_make_rejects_projection_replaced_after_parsing(self):
        with tempfile.TemporaryDirectory(prefix="devkit-make-plan-") as temporary:
            base = Path(temporary)
            root, next_root = base / "project", base / "next"
            write_rust_fixture(root)
            shutil.copytree(root, next_root)
            extra = next_root / "apps/extra"
            (extra / "src").mkdir(parents=True)
            (extra / "Cargo.toml").write_text('[package]\nname="extra"\nversion="1.0.0"\nedition="2024"\n')
            (extra / "src/main.rs").write_text("fn main() {}\n")
            (next_root / "Cargo.toml").write_text('[workspace]\nresolver="3"\nmembers=["apps/api","apps/extra"]\n')
            with (next_root / "Cargo.lock").open("a") as lock:
                lock.write('\n[[package]]\nname="extra"\nversion="1.0.0"\n')
            accept_runtime(next_root, native=True)
            shutil.copytree(next_root / "apps/extra", root / "apps/extra")
            local = root / "Makefile"
            local.write_text(local.read_text() + "\nsetup-rust-workspace: replace-projection\n"
                             "replace-projection:\n\t@cp -a ../next/.devkit/. .devkit/\n")
            failed = run("make", "--no-print-directory", "-C", str(root), "setup", check=False, timeout=10)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("Accepted Make plan changed during this invocation", failed.stderr)

    def test_early_reservation_on_linked_checkout_requires_no_docker_daemon(self):
        with tempfile.TemporaryDirectory(prefix="devkit-linked-reservation-") as temporary:
            base = Path(temporary)
            root = base / "main checkout"
            linked = base / "review checkout"
            write_rust_fixture(root)
            manifest = root / ".devkit/manifest.json"
            state = json.loads(manifest.read_text())
            state["components"]["apps/api"]["development"]["owner"] = "managed"
            manifest.write_text(json.dumps(state))
            accept_runtime(root)
            run("git", "-C", str(root), "init", "-b", "main")
            run("git", "-C", str(root), "add", ".")
            run("git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-m", "Create test checkout")
            run("git", "-C", str(root), "worktree", "add", "-b", "review/api", str(linked))
            environment = dict(env(), DOCKER_HOST=f"unix://{base / 'unavailable.sock'}",
                               DEVKIT_CACHE_DIR=str(base / "cache"),
                               DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}-{branch}.example.test")
            loader = linked / ".devkit/runtime/devkit.sh"
            for _ in range(2):
                result = run("sh", str(loader), "cli", "stand", "reserve", ".", "--json",
                             cwd=linked, env=environment, timeout=4)
                self.assertTrue(json.loads(result.stdout)["result"]["reserved"])
                result = run("make", "--no-print-directory", "-C", str(linked), "info", "json=1",
                             env=environment, timeout=4)
                info = json.loads(result.stdout)["result"]
                self.assertEqual(info["worktreeKind"], "linked")
                self.assertEqual(info["branch"], "review/api")
                self.assertEqual(info["standState"], "stopped")
                port = info["standPorts"][0]
                self.assertEqual(port["localUrl"], f"http://127.0.0.1:{port['first']}")
                self.assertEqual(port["previewUrl"], f"https://{port['first']}-review-api.example.test")
            receipt = linked / ".devkit/state/ports.json"
            saved = receipt.read_bytes()
            receipt.unlink()
            try:
                for action in ("reserve", "remove"):
                    result = run("sh", str(loader), "cli", "stand", action, ".",
                                 cwd=linked, env=environment, check=False, timeout=4)
                    self.assertIn("unexplained claim", result.stderr)
                    self.assertFalse(receipt.exists())
            finally:
                receipt.write_bytes(saved)
            self.assertFalse((linked / ".devkit/state/stand.active").exists())
            for kind in ("state", "cache"):
                (linked / ".devkit" / kind).rename(base / ("saved-" + kind))
            for cleanup in ([], ["cleanup=1"]):
                result = run("make", "--no-print-directory", "-C", str(linked), "down", *cleanup,
                             env=environment, check=False, timeout=4)
                self.assertIn("Stand ownership history was lost", result.stderr)
            self.assertFalse((linked / ".devkit/state").exists())

    def test_linked_worktree_dotenv_inheritance_live_overrides_detached_head_and_status_filter(self):
        with tempfile.TemporaryDirectory(prefix="devkit-linked-dotenv-") as temporary:
            base = Path(temporary)
            root = base / "main with space"
            linked = base / "linked with space"
            detached = base / "detached with space"
            source = base / "development checkout"
            write_fixture(root, apps=("main", "api"), package_profiles={"apps/main": "web", "apps/api": "node"})
            accept_runtime(root, package_profiles={"apps/main": "web", "apps/api": "node"})
            token = "dotenv-" + uuid.uuid4().hex
            labels = {LABEL: token}
            server_js = (
                "import http from 'node:http'; import { configurePreviewHosts, hostPolicy } from '/devkit-env/preview.js';"
                "const server = { allowedHosts: [] }; configurePreviewHosts(server);"
                "const allows = hostPolicy(server.allowedHosts);"
                "http.createServer((req, res) => {"
                "  if (!allows(req.headers.host)) { res.statusCode = 403; res.end('blocked'); return; }"
                "  res.statusCode = 200; res.end(JSON.stringify({ allowed: server.allowedHosts, secret: process.env.SECRET_TOKEN ?? null }));"
                "}).listen(8888, '0.0.0.0');"
            )
            api_js = "import http from 'node:http'; http.createServer((_q, s) => s.end('api')).listen(8080, '0.0.0.0');"
            compose_spec = {
                "services": {
                    "main": {
                        "image": "${DEVKIT_NODE_IMAGE:?}",
                        "command": ["node", "--input-type=module", "-e", server_js],
                        "ports": [{"target": 8888, "published": "0", "host_ip": "127.0.0.1"}],
                        "volumes": [{"type": "bind", "source": str(REPO / "packages/env/src"), "target": "/devkit-env", "read_only": True}],
                        "labels": labels,
                    },
                    "api": {
                        "image": "${DEVKIT_NODE_IMAGE:?}",
                        "command": ["node", "--input-type=module", "-e", api_js],
                        "ports": [{"target": 8080, "published": "0", "host_ip": "127.0.0.1"}],
                        "labels": labels,
                    },
                },
                "networks": {"default": {"labels": labels}},
            }
            (root / "compose.yaml").write_text(json.dumps(compose_spec) + "\n")
            run("git", "-C", str(root), "init", "-b", "main")
            run("git", "-C", str(root), "add", ".")
            run("git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-m", "init")
            head_short = run("git", "-C", str(root), "rev-parse", "--short", "HEAD").stdout.strip()
            run("git", "-C", str(root), "worktree", "add", "-b", "feat/ui", str(linked))
            run("git", "-C", str(root), "worktree", "add", "--detach", str(detached), "HEAD")

            run("git", "-C", str(root), "worktree", "add", "-b", "release/next", str(source))
            (root / ".env").write_text("DEVKIT_PREVIEW_URL_TEMPLATE=https://frozen.example.test\n")
            run("git", "-C", str(linked), "config", "--local", "devkit.previewSourceBranch", "release/next")
            (source / ".env").write_text(
                "SECRET_TOKEN=super-secret-value\nDEVKIT_PREVIEW_URL_TEMPLATE=https://{port}--{branch}.example.test\n"
            )
            clean_env = {k: v for k, v in env().items() if k != "DEVKIT_PREVIEW_URL_TEMPLATE"}
            clean_env["DEVKIT_CACHE_DIR"] = str(base / "cache")

            try:
                # 1. Early stand reserve + make info in linked worktree inherit the selected source .env.
                loader = linked / ".devkit/runtime/devkit.sh"
                run("make", "--no-print-directory", "-C", str(linked), "down", env=clean_env)
                reserved = json.loads(run("sh", str(loader), "cli", "stand", "reserve", ".", "--json",
                                          cwd=linked, env=clean_env).stdout)["result"]
                self.assertTrue(reserved["reserved"])
                info = json.loads(run("make", "--no-print-directory", "-C", str(linked), "info", "json=1",
                                      env=clean_env).stdout)["result"]
                self.assertEqual(info["standState"], "stopped")
                by_svc = {p["service"]: p for p in info["standPorts"]}
                web_port = by_svc["main"]["first"]
                self.assertEqual(by_svc["main"]["previewUrl"], f"https://{web_port}--feat-ui.example.test")

                # 2. Live override & empty reset on stopped stand update standPorts immediately without stand reserve.
                (linked / ".env").write_text("DEVKIT_PREVIEW_URL_TEMPLATE=https://{port}.local-wt.example.test\n")
                local_info = json.loads(run("make", "--no-print-directory", "-C", str(linked), "info", "json=1",
                                            env=clean_env).stdout)["result"]
                self.assertEqual(
                    next(p for p in local_info["standPorts"] if p["service"] == "main")["previewUrl"],
                    f"https://{web_port}.local-wt.example.test",
                )
                status_stopped = json.loads(run(str(ENGINE), "status", str(linked), "--json",
                                                env=clean_env).stdout)["result"]
                self.assertEqual(
                    next(p for p in status_stopped["standPorts"] if p["service"] == "main")["previewUrl"],
                    f"https://{web_port}.local-wt.example.test",
                )
                # Empty process env overrides both <linked>/.env and the selected source .env.
                empty_proc_env = dict(clean_env, DEVKIT_PREVIEW_URL_TEMPLATE="")
                self.assertIsNone(
                    next(p for p in json.loads(run(str(ENGINE), "status", str(linked), "--json", env=empty_proc_env).stdout)["result"]["standPorts"] if p["service"] == "main")["previewUrl"]
                )
                # Empty <linked>/.env resets without falling through to the selected source .env.
                (linked / ".env").write_text("DEVKIT_PREVIEW_URL_TEMPLATE= # disable\n")
                self.assertIsNone(
                    next(p for p in json.loads(run("make", "--no-print-directory", "-C", str(linked), "info", "json=1", env=clean_env).stdout)["result"]["standPorts"] if p["service"] == "main")["previewUrl"]
                )
                # Invalid/symlink .env on stopped stand degrades make info to unknown + empty arrays, while CLI status/reserve fail.
                (linked / ".env").unlink()
                (linked / ".env").symlink_to(root / ".env")
                bad_stopped = json.loads(run("make", "--no-print-directory", "-C", str(linked), "info", "json=1",
                                             env=clean_env).stdout)["result"]
                self.assertEqual(bad_stopped["standState"], "unknown")
                self.assertEqual(bad_stopped["services"], [])
                self.assertEqual(bad_stopped["standPorts"], [])
                self.assertNotEqual(run(str(ENGINE), "status", str(linked), "--json", env=clean_env, check=False).returncode, 0)
                self.assertNotEqual(run("sh", str(loader), "cli", "stand", "reserve", ".", cwd=linked, env=clean_env, check=False).returncode, 0)
                (linked / ".env").unlink()

                # 3. Launch linked stand inheriting the selected source .env: Vite hostPolicy allows rendered Host (200), blocks foreign Host (403), and SECRET_TOKEN never leaks.
                run("make", "--no-print-directory", "-C", str(linked), "setup", env=clean_env)
                run("make", "--no-print-directory", "-C", str(linked), "up", "app=main", env=clean_env)
                expected_host = f"{web_port}--feat-ui.example.test"
                req_ok = urllib.request.Request(f"http://127.0.0.1:{web_port}/", headers={"Host": expected_host})
                with urllib.request.urlopen(req_ok, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.load(resp)
                self.assertEqual(payload["allowed"], [expected_host])
                self.assertIsNone(payload["secret"])
                linked_project = "devkit-" + hashlib.sha256(str(linked.resolve()).encode()).hexdigest()[:16]
                inspected = container(linked_project + "-main-1")
                self.assertFalse(any("SECRET_TOKEN" in entry or "super-secret-value" in entry for entry in inspected["Config"]["Env"]))
                req_blocked = urllib.request.Request(f"http://127.0.0.1:{web_port}/", headers={"Host": "evil.example.test"})
                with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                    urllib.request.urlopen(req_blocked, timeout=3)
                self.assertEqual(ctx_err.exception.code, 403)

                # Direct `devkit task status --app main` filters Leased lines to only `main` (api is stopped, main is running -> no `Leased api` line).
                task_status_main = run(str(ENGINE), "task", "status", "--root", str(linked), "--app", "main", env=clean_env).stdout
                self.assertIn("Service main", task_status_main)
                self.assertNotIn("Leased api", task_status_main)
                task_status_api = run(str(ENGINE), "task", "status", "--root", str(linked), "--app", "api", env=clean_env).stdout
                self.assertIn("Leased api", task_status_api)
                self.assertNotIn("Service main", task_status_api)

                # 4. Changing the selected source .env while <linked> is running sets pendingRestart=true while keeping applied URL in services and standPorts.
                (source / ".env").write_text("DEVKIT_PREVIEW_URL_TEMPLATE=https://changed-{port}--{branch}.example.test\n")
                for cmd_out in (
                    run("make", "--no-print-directory", "-C", str(linked), "info", "json=1", env=clean_env).stdout,
                    run(str(ENGINE), "status", str(linked), "--json", env=clean_env).stdout,
                ):
                    res = json.loads(cmd_out)["result"]
                    svc = next(s for s in res["services"] if s["service"] == "main")
                    self.assertTrue(svc["pendingRestart"])
                    self.assertEqual(svc["previewUrls"], [f"https://{expected_host}"])
                    main_res = next(p for p in res["standPorts"] if p["service"] == "main")
                    self.assertEqual(main_res["previewUrl"], f"https://{expected_host}")
                    api_res = next(p for p in res["standPorts"] if p["service"] == "api")
                    self.assertTrue(api_res["previewUrl"].startswith("https://changed-"))

                # While `task.lock` is held (`busy == true`, e.g. active `make dev`), `make info` never advertises unapplied `.env` URLs.
                with (linked / ".devkit/state/task.lock").open("r+b") as lock_file:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        busy_info = json.loads(
                            run("make", "--no-print-directory", "-C", str(linked), "info", "json=1", env=clean_env).stdout
                        )["result"]
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                self.assertEqual(busy_info["standState"], "unknown")
                self.assertEqual(busy_info["services"], [])
                self.assertTrue(all(p["previewUrl"] is None for p in busy_info["standPorts"]))

                # Unmanaged container claiming stopped service `api` prevents both `info` and `status` from advertising a live `.env` URL for `api`.
                orphan_api = f"devkit-orphan-{token}"
                run(
                    "docker", "run", "--detach", "--pull", "never", "--name", orphan_api,
                    "--label", f"{LABEL}={token}",
                    "--label", f"com.docker.compose.project={linked_project}",
                    "--label", "com.docker.compose.service=api",
                    IMAGE, "node", "-e", "setTimeout(()=>{},25000)",
                )
                try:
                    orphan_info = json.loads(
                        run("make", "--no-print-directory", "-C", str(linked), "info", "json=1", env=clean_env).stdout
                    )["result"]
                    self.assertEqual(orphan_info["standState"], "unknown")
                    self.assertEqual(
                        next(p for p in orphan_info["standPorts"] if p["service"] == "main")["previewUrl"],
                        f"https://{expected_host}",
                    )
                    self.assertIsNone(next(p for p in orphan_info["standPorts"] if p["service"] == "api")["previewUrl"])
                    orphan_status = json.loads(
                        run(str(ENGINE), "status", str(linked), "--json", env=clean_env).stdout
                    )["result"]
                    self.assertIsNone(next(p for p in orphan_status["standPorts"] if p["service"] == "api")["previewUrl"])
                finally:
                    run("docker", "rm", "--force", orphan_api)

                # `--app api` filters reservations before rendering, so a 63-byte label valid for `api` (3 chars)
                # does not fail on unselected running `main` (4 chars -> 64-byte label).
                long_prefix = "x" * 59
                (linked / ".env").write_text(f"DEVKIT_PREVIEW_URL_TEMPLATE=https://{long_prefix}-{{service}}.example.test\n")
                app_info = json.loads(
                    run("make", "--no-print-directory", "-C", str(linked), "info", "app=api", "json=1", env=clean_env).stdout
                )["result"]
                self.assertEqual(
                    app_info["standPorts"][0]["previewUrl"],
                    f"https://{long_prefix}-api.example.test",
                )
                app_task_status = run(
                    str(ENGINE), "task", "status", "--root", str(linked), "--app", "api", env=clean_env
                ).stdout
                self.assertIn(f"https://{long_prefix}-api.example.test", app_task_status)
                (linked / ".env").unlink()

                # Invalid .env on running stand degrades make info to unknown + empty arrays, while up/status fail.
                (linked / ".env").write_text("DEVKIT_PREVIEW_URL_TEMPLATE=https://$BAD_EXPANSION.example.test\n")
                bad_running = json.loads(run("make", "--no-print-directory", "-C", str(linked), "info", "json=1",
                                             env=clean_env).stdout)["result"]
                self.assertEqual(bad_running["standState"], "unknown")
                self.assertEqual(bad_running["services"], [])
                self.assertEqual(bad_running["standPorts"], [])
                self.assertNotEqual(run("make", "--no-print-directory", "-C", str(linked), "up", "app=main", env=clean_env, check=False).returncode, 0)
                self.assertNotEqual(run(str(ENGINE), "status", str(linked), "--json", env=clean_env, check=False).returncode, 0)
                (linked / ".env").unlink()

                # 5. Detached HEAD worktree keeps branch=null in info and pendingRestart=false across info and status,
                # and `stand::inspection::prepare` ignores non-Devkit `.env` keys (`--env-file /dev/null`) and `COMPOSE_*` env vars.
                (detached / ".env").write_text(
                    "DEVKIT_PREVIEW_URL_TEMPLATE=https://{port}--{branch}.example.test\n"
                    'UNCLOSED_COMPOSE_SECRET="should-never-be-parsed-by-compose\n'
                    "FOREIGN_COMPOSE_REQ=${MISSING_COMPOSE_VAR:?must-not-evaluate}\n"
                )
                poisoned_compose_env = dict(clean_env, COMPOSE_ENV_FILES="/nonexistent-compose-env-file")
                run("make", "--no-print-directory", "-C", str(detached), "setup", env=poisoned_compose_env)
                run("make", "--no-print-directory", "-C", str(detached), "up", "app=main", env=poisoned_compose_env)
                det_info = json.loads(run("make", "--no-print-directory", "-C", str(detached), "info", "json=1",
                                          env=clean_env).stdout)["result"]
                self.assertIsNone(det_info["branch"])
                self.assertFalse(det_info["services"][0]["pendingRestart"])
                self.assertIn(f"detached-{head_short}", det_info["services"][0]["previewUrls"][0])
                det_status = json.loads(run(str(ENGINE), "status", str(detached), "--json",
                                            env=clean_env).stdout)["result"]
                self.assertFalse(det_status["services"][0]["pendingRestart"])
            finally:
                for wt_dir in (linked, detached):
                    if wt_dir.exists():
                        (wt_dir / ".env").unlink(missing_ok=True)
                        run("make", "--no-print-directory", "-C", str(wt_dir), "down", "cleanup=1",
                            env=clean_env, check=False)

    def test_make_metadata_ignores_nonregular_projection_and_manifest(self):
        import fcntl

        with tempfile.TemporaryDirectory(prefix="devkit-worktree-info-") as temporary:
            base = Path(temporary)
            root = base / "checkout with space"
            write_rust_fixture(root)
            run("git", "init", "-b", "main", str(root))
            make = ["make", "--no-print-directory", "-C", str(root)]
            initial = json.loads(run(*make, "info", "json=1", timeout=4).stdout)
            self.assertEqual(initial["command"], "info")
            self.assertEqual(initial["result"]["branch"], "main")
            self.assertEqual(initial["result"]["worktreeKind"], "main")
            self.assertEqual(initial["result"]["apps"], ["api"])
            self.assertEqual(initial["result"]["standState"], "stopped")
            self.assertEqual(initial["result"]["readiness"], "setup-required")
            self.assertEqual(initial, json.loads(run(*make, "status", "json=1", timeout=4).stdout))
            state = root / ".devkit/state"
            self.assertFalse(state.exists())
            run(*make, "recover", timeout=4)
            self.assertFalse(state.exists())
            state.mkdir()
            with (state / "task.lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
                started = time.monotonic()
                busy = json.loads(run(*make, "info", "json=1", timeout=4).stdout)["result"]
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(busy["lock"]["state"], "busy")
                self.assertEqual(busy["standState"], "unknown")
            for name in ("manifest.json", "project.mk", "tooling-profiles.json"):
                path = root / ".devkit" / name
                original = path.read_bytes()
                path.unlink()
                os.mkfifo(path)
                try:
                    self.assertIn("make exec", run(*make, "help", timeout=3).stdout)
                    run(*make, "info", "json=1", timeout=3)
                    run(*make, "recover", timeout=3)
                    if name != "tooling-profiles.json":
                        failed = run(*make, "check", check=False, timeout=3)
                        self.assertIn("cannot read accepted Make projection", failed.stderr)
                finally:
                    path.unlink()
                    path.write_bytes(original)
            import resource
            cargo = root / "apps/api/Cargo.toml"
            with cargo.open("r+b") as manifest:
                manifest.truncate(256 * 1024 * 1024)
            result = run(*make, "info", "json=1", timeout=3, preexec_fn=lambda: resource.setrlimit(
                resource.RLIMIT_AS, (128 * 1024 * 1024, 128 * 1024 * 1024)))
            self.assertEqual(json.loads(result.stdout)["result"]["readiness"], "unknown")

    def test_make_info_bounds_local_dependency_artifacts(self):
        import resource

        with tempfile.TemporaryDirectory(prefix="devkit-info-dependency-") as temporary:
            root = Path(temporary) / "checkout"
            write_rust_fixture(root)
            app = root / "apps/web"
            app.mkdir()
            (app / "package.json").write_text(json.dumps({"name": "web", "version": "1.0.0", "private": True,
                "scripts": {name: "true" for name in ("check", "fix", "test", "build", "dev")}}))
            (root / "package.json").write_text(json.dumps({"name": "fixture", "version": "1.0.0", "private": True}))
            (root / "pnpm-lock.yaml").write_text(json.dumps({"lockfileVersion": "9.0", "importers": {".": {}, "apps/web": {}}}))
            (root / "pnpm-workspace.yaml").write_text(json.dumps({"packages": ["apps/web"], "nodeLinker": "isolated",
                "packageImportMethod": "hardlink", "verifyDepsBeforeRun": False,
                "patchedDependencies": {"example@1.0.0": "example.patch"}}))
            patch = root / "example.patch"
            patch.write_text("diff --git a/package.json b/package.json\n")
            accept_runtime(root)
            described = run(str(ENGINE), "describe", str(root), "--json")
            self.assertIn("example.patch", json.loads(described.stdout)["result"]["inputs"]["files"])
            with patch.open("r+b") as source:
                source.truncate(256 * 1024 * 1024)
            limit = 128 * 1024 * 1024
            info = run("make", "--no-print-directory", "-C", str(root), "info", "json=1", timeout=3,
                       preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_AS, (limit, limit)))
            self.assertEqual(json.loads(info.stdout)["result"]["readiness"], "unknown")

    def test_wrong_accepted_engine_version_is_rejected_before_docker(self):
        with tempfile.TemporaryDirectory(prefix="devkit-engine-version-") as temporary:
            base = Path(temporary)
            root = base / "checkout with space"
            write_rust_fixture(root)
            wrong = "9.9.9" if VERSION != "9.9.9" else "9.9.8"
            manifest = root / ".devkit/manifest.json"
            state = json.loads(manifest.read_text())
            state["version"] = wrong
            manifest.write_text(json.dumps(state) + "\n")
            pins = root / ".devkit/runtime/toolchains.env"
            pins.write_text(pins.read_text().replace("DEVKIT_VERSION=" + VERSION, "DEVKIT_VERSION=" + wrong))
            seal_runtime(root)
            fake = base / "bin"
            fake.mkdir()
            log = base / "docker-called"
            docker = fake / "docker"
            docker.write_text("#!/bin/sh\nprintf called >> \"$ENGINE_VERSION_DOCKER_LOG\"\nexit 91\n")
            docker.chmod(0o755)
            environment = dict(env(), PATH=str(fake) + os.pathsep + os.environ["PATH"],
                               ENGINE_VERSION_DOCKER_LOG=str(log))
            result = run(str(ENGINE), "task", "doctor", "--root", str(root),
                         env=environment, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Accepted engine version differs from its build", result.stderr)
            self.assertFalse(log.exists(), "Version mismatch reached Docker")


class ComposeCompatibilityTests(unittest.TestCase):
    def test_runtime_and_lifecycle_refuse_old_compose_before_configuration(self):
        with tempfile.TemporaryDirectory(prefix="devkit-compose-compat-") as temporary:
            base = Path(temporary)
            root = base / "checkout with space"
            write_rust_fixture(root)
            fake = base / "bin"
            fake.mkdir()
            docker = fake / "docker"
            docker.write_text('''#!/usr/bin/python3
import json, os, pathlib, sys
argv = sys.argv[1:]
with pathlib.Path(os.environ['COMPAT_DOCKER_LOG']).open('a') as log:
    log.write(json.dumps(argv)+'\\n')
if argv == ['compose', 'version', '--short']:
    print(os.environ['COMPAT_COMPOSE_VERSION'])
elif argv == ['info', '--format', '{{json .}}']:
    print(json.dumps({'OSType': 'linux', 'Architecture': os.uname().machine, 'ClientInfo': {'Context': 'default'}}))
elif argv == ['context', 'inspect', '--format', '{{.Name}}\\n{{.Endpoints.docker.Host}}']:
    print('default\\nunix:///var/run/docker.sock')
elif argv[0] == 'compose' and 'config' in argv:
    print(json.dumps({'services': {'api': {}}}))
elif argv[0] == 'compose' and 'ps' in argv:
    print(json.dumps({'ID': 'a'*64, 'Service': 'api', 'Name': 'COMPAT_STATUS_READY', 'State': 'running', 'Status': 'Up'}))
else:
    print('unexpected Docker query: '+repr(argv), file=sys.stderr)
    sys.exit(90)
''')
            docker.chmod(0o755)
            log = base / "docker.jsonl"
            for version in ("2.38.2", "5.0.0", "v5.6.0-desktop.1"):
                for surface, argv in (
                        ("runtime", [str(ENGINE), "task", "status", "--root", str(root)]),
                        ("lifecycle", [str(FIXTURE), str(root), "--compose-inventory"])):
                    with self.subTest(version=version, surface=surface):
                        log.write_text("")
                        environment = dict(env(), PATH=str(fake)+os.pathsep+os.environ["PATH"],
                                           COMPAT_DOCKER_LOG=str(log), COMPAT_COMPOSE_VERSION=version)
                        result = run(*argv, check=False, env=environment)
                        calls = [json.loads(line) for line in log.read_text().splitlines()]
                        if version == "2.38.2":
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn("Compose >=5.0.0", result.stderr)
                            self.assertEqual(calls, [["compose", "version", "--short"]],
                                             "unsupported Compose reached configuration or daemon queries")
                        else:
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertFalse(any(call[:1] == ["context"] for call in calls),
                                             f"native default Linux context ran extra docker context calls: {calls}")
                            if surface == "runtime":
                                self.assertIn("COMPAT_STATUS_READY", result.stdout)
                            else:
                                self.assertEqual(json.loads(result.stdout)["services"], ["api"])
                                self.assertTrue(any("config" in call for call in calls))


class DoctorSnapshotTests(unittest.TestCase):
    def test_doctor_rechecks_admitted_snapshot_after_external_query(self):
        # Real admission and CLI, with only Docker's read-only query boundary
        # controlled. This regression needs neither a daemon nor prepared images.
        with tempfile.TemporaryDirectory(prefix="devkit-doctor-snapshot-") as temporary:
            base = Path(temporary)
            root = base / "checkout with space"
            recipe = write_rust_fixture(root)
            (root / ".devkit/state").mkdir(exist_ok=True)
            image_id = "sha256:" + "a" * 64
            (root / ".devkit/state/rust-image.json").write_text(json.dumps({
                "schemaVersion": 1, "platform": "linux/" + linux_arch(),
                "imageId": image_id, "recipeSha256": recipe,
            }))
            fake = base / "bin"
            fake.mkdir()
            docker = fake / "docker"
            docker.write_text('''#!/usr/bin/python3
import json, os, pathlib, sys, time
argv = sys.argv[1:]
base = pathlib.Path(os.environ['DOCTOR_SNAPSHOT_BASE'])
if argv[:2] == ['compose', 'version']:
    print('v5.0.0')
elif argv == ['info', '--format', '{{json .}}']:
    print(json.dumps({'OSType': 'linux', 'Architecture': os.uname().machine, 'ClientInfo': {'Context': 'default'}}))
elif argv == ['context', 'inspect', '--format', '{{.Name}}\\n{{.Endpoints.docker.Host}}']:
    print('default\\nunix:///var/run/docker.sock')
elif argv[:2] == ['image', 'inspect']:
    if (base/'armed').exists():
        (base/'ready').write_text('admission finished before image query')
        deadline = time.monotonic() + 5
        while not (base/'go').exists():
            if time.monotonic() > deadline:
                sys.exit(89)
            time.sleep(.01)
    platform = os.environ['DOCTOR_SNAPSHOT_PLATFORM']
    if argv[3] == '{{.Os}}/{{.Architecture}}':
        print(platform)
    else:
        print('sha256:' + 'a'*64, platform, os.environ['DOCTOR_SNAPSHOT_RECIPE'], platform, sep='\\n')
elif argv[:2] in (["image", "tag"], ["container", "ls"]) or argv[0] == "run":
    pass
else:
    print('unexpected Docker query: '+repr(argv), file=sys.stderr)
    sys.exit(90)
''')
            docker.chmod(0o755)
            environment = dict(env(), PATH=str(fake)+os.pathsep+os.environ["PATH"],
                               DEVKIT_CACHE_DIR=str(base / "cache"),
                               DOCTOR_SNAPSHOT_BASE=str(base), DOCTOR_SNAPSHOT_RECIPE=recipe,
                               DOCTOR_SNAPSHOT_PLATFORM='linux/' + linux_arch())
            run(str(ENGINE), "task", "setup-rust", "--root", str(root), env=environment, timeout=12)
            argv = [str(ENGINE), "task", "doctor", "--root", str(root)]
            baseline = run(*argv, env=environment, timeout=12)
            self.assertIn("accepted components verified", baseline.stdout)
            evidence = {"engineSha256": hashlib.sha256(ENGINE.read_bytes()).hexdigest(),
                        "baseline": {"code": baseline.returncode, "stdout": baseline.stdout}, "cases": []}
            for mutation in ("native-lock", "manifest-generation"):
                with self.subTest(mutation=mutation):
                    for name in ("ready", "go"):
                        (base / name).unlink(missing_ok=True)
                    (base / "armed").touch()
                    path = root / ("Cargo.lock" if mutation == "native-lock" else ".devkit/manifest.json")
                    original = path.read_bytes()
                    child = subprocess.Popen(argv, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        wait_until(lambda: (base / "ready").exists() or child.poll() is not None, timeout=5)
                        self.assertTrue((base / "ready").exists(), "doctor exited before the query barrier")
                        if mutation == "native-lock":
                            path.write_bytes(original+b"\n")
                        else:
                            state = json.loads(original)
                            state["generation"] = "11111111-1111-4111-8111-111111111111"
                            path.write_text(json.dumps(state)+"\n")
                        self.assertNotEqual(path.read_bytes(), original)
                        (base / "go").touch()
                        stdout, stderr = child.communicate(timeout=12)
                        evidence["cases"].append({"mutation": mutation, "code": child.returncode,
                                                  "stdout": stdout, "stderr": stderr})
                        self.assertNotEqual(child.returncode, 0, "doctor reported stale success after admitted input changed")
                        self.assertNotIn("accepted components verified", stdout)
                        self.assertIn("changed", stderr.lower())
                    finally:
                        if child.poll() is None:
                            child.kill()
                            child.communicate(timeout=5)
                        path.write_bytes(original)
                        (base / "armed").unlink(missing_ok=True)
            print("Doctor snapshot evidence: " + json.dumps(evidence), flush=True)


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global RUNTIME_SOURCE
        run("docker", "image", "inspect", IMAGE)
        run("docker", "compose", "version")
        if not ENGINE.is_file() or not FIXTURE.is_file():
            raise AssertionError("Build the native devkit and runtime_fixture example first")
        cls.capture = tempfile.TemporaryDirectory(prefix="devkit-runtime-source-")
        captured = Path(cls.capture.name)
        shutil.copytree(RUNTIME_SOURCE, captured / "runtime")
        RUNTIME_SOURCE = captured / "runtime"
        records = [(str(path.relative_to(RUNTIME_SOURCE)), hashlib.sha256(path.read_bytes()).hexdigest())
                   for path in sorted(RUNTIME_SOURCE.rglob("*")) if path.is_file()]
        print("Runtime test source: " + json.dumps({
            "runtime": hashlib.sha256(json.dumps(records, separators=(",", ":")).encode()).hexdigest(),
            "nativeEngine": hashlib.sha256(ENGINE.read_bytes()).hexdigest(),
            "nodeImage": IMAGE}), flush=True)

    @classmethod
    def tearDownClass(cls):
        cls.capture.cleanup()

    def setUp(self):
        global CACHE_OVERRIDE
        self.temp = tempfile.TemporaryDirectory(prefix="devkit-runtime-test-")
        self.base = Path(self.temp.name)
        CACHE_OVERRIDE = self.base / "cache"
        self.root = self.base / "checkout with space"
        self.token = uuid.uuid4().hex
        self.resources = []
        self.tokens = {}
        self.projects = []
        self.images = []

    def tearDown(self):
        global CACHE_OVERRIDE
        CACHE_OVERRIDE = None
        errors = []
        for name in self.resources:
            found = container(name)
            if found:
                if found["Config"]["Labels"].get(LABEL) != self.tokens.get(name, self.token):
                    errors.append(f"unexpected ownership: {name}")
                else:
                    run("docker", "rm", "--force", name)
            if container(name):
                errors.append(f"container left: {name}")
        for project, root, volume in self.projects:
            for kind, name in (("network", project + "_default"), ("volume", volume)):
                found = run("docker", kind, "inspect", name, check=False)
                if found.returncode == 0:
                    labels = json.loads(found.stdout)[0].get("Labels", {})
                    if labels.get(LABEL) != self.token:
                        errors.append(f"unexpected {kind} ownership: {name}")
                    else:
                        run("docker", kind, "rm", name)
        for tag in self.images:
            found = run("docker", "image", "inspect", tag, check=False)
            if found.returncode == 0:
                image = json.loads(found.stdout)[0]
                if image["Config"].get("Labels", {}).get(LABEL) != self.token:
                    errors.append("unexpected image ownership: " + tag)
                else:
                    removed = run("docker", "image", "rm", image["Id"], check=False)
                    if removed.returncode:
                        errors.append("could not remove owned image: " + tag)
        self.temp.cleanup()
        self.assertEqual(errors, [])

    def make(self, *args, check=True, **kwargs):
        return run("make", "--no-print-directory", "-C", str(self.root), *args, check=check, **kwargs)

    def owned_name(self):
        name = "devkit-runtime-test-" + self.token + "-" + str(len(self.resources))
        self.resources.append(name)
        return name

    def test_stand_remove_releases_owned_resources_and_preserves_external_data(self):
        write_fixture(self.root)
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        name = project + "-main-1"
        self.resources.append(name)
        labels = {LABEL: self.token}
        external = "devkit-external-" + self.token
        run("docker", "volume", "create", "--label", f"{LABEL}={self.token}", external)
        provider = self.owned_name()
        run("docker", "create", "--name", provider, "--label", f"{LABEL}={self.token}", "--volume", "/borrowed", IMAGE, "true")
        borrowed = container(provider)["Mounts"][0]["Name"]
        spec = {"services": {"main": {"image": "${DEVKIT_NODE_IMAGE:?}", "labels": labels,
                        "command": ["node", "-e", "setTimeout(()=>{},120000)"],
                        "ports": ["127.0.0.1:0:3000"], "volumes_from": ["container:" + provider],
                        "volumes": ["state:/state", "external:/external", "protect:/protect", "/anonymous"]}},
                "volumes": {"state": {"labels": labels}, "external": {"external": True, "name": external},
                            "protect": {"labels": labels}},
                "networks": {"default": {"labels": labels}}}
        compose = self.root / "compose.yaml"
        compose.write_text(json.dumps(spec))
        loader = self.root / ".devkit/runtime/devkit.sh"
        history = self.root / ".devkit/state/stand.history.json"
        ports = self.root / ".devkit/state/ports.json"
        actors = self.root / ".devkit/state/stand.active"
        protected = None
        try:
            self.make("setup", timeout=240)
            self.make("up", timeout=120)
            mounted = {m["Destination"]: m["Name"] for m in container(name)["Mounts"] if m["Type"] == "volume"}
            owned = mounted["/state"]
            anonymous = mounted["/anonymous"]
            protected = mounted["/protect"]
            self.assertEqual(mounted["/external"], external)
            self.assertEqual(mounted["/borrowed"], borrowed)
            self.make("down", "cleanup=1", timeout=90)
            self.assertEqual(run("docker", "volume", "inspect", owned).returncode, 0)
            self.assertEqual(json.loads(self.make("info", "json=1").stdout)["result"]["standState"], "stopped")
            self.make("up", timeout=120)
            self.assertIn(owned, [m.get("Name") for m in container(name)["Mounts"]])
            spec["services"]["main"]["ports"] = []
            compose.write_text(json.dumps(spec))
            self.make("up", timeout=120)
            before = {path: path.read_bytes() for path in (ports, actors) if path.exists()}
            self.assertEqual(json.loads(before[ports])["groups"], [])
            for path in before:
                path.unlink()
            try:
                for args in (("down",), ("down", "cleanup=1")):
                    refused = self.make(*args, check=False)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("lack an ownership receipt", refused.stderr)
                observed = json.loads(self.make("info", "json=1").stdout)["result"]
                self.assertEqual(observed["standState"], "unknown")
                self.assertTrue(container(name)["State"]["Running"])
            finally:
                for path, data in before.items():
                    path.write_bytes(data)
            # Protect another persisted volume even after its last service mount disappears.
            spec["services"]["main"]["volumes"].remove("external:/external")
            spec["services"]["main"]["volumes"].remove("protect:/protect")
            spec["volumes"]["protect"] = {"external": {"name": protected}}
            compose.write_text(json.dumps(spec))
            run("docker", "rm", provider)
            other_context = dict(env(), DOCKER_CONTEXT="default")
            failed = run("sh", str(loader), "cli", "stand", "remove", ".", cwd=self.root,
                         env=other_context, check=False, timeout=30)
            self.assertIn("original Docker context", failed.stderr)
            self.assertTrue(container(name)["State"]["Running"])
            for _ in range(2):
                run("sh", str(loader), "cli", "stand", "remove", ".", cwd=self.root, timeout=90)
            self.assertIsNone(container(name))
            self.assertFalse((self.root / ".devkit/state/ports.json").exists())
            for volume in (owned, anonymous):
                self.assertNotEqual(run("docker", "volume", "inspect", volume, check=False).returncode, 0)
            self.assertIn(external, run("docker", "volume", "inspect", external).stdout)
            self.assertIn(borrowed, run("docker", "volume", "inspect", borrowed).stdout)
            self.assertIn(protected, run("docker", "volume", "inspect", protected).stdout)
            self.assertTrue(json.loads(history.read_text())["cleaned"])
            refused = self.make("up", check=False)
            self.assertIn("Stand is retired", refused.stderr)
        finally:
            run("sh", str(loader), "cli", "stand", "remove", ".", cwd=self.root, timeout=90, check=False)
            run("docker", "rm", provider, check=False)
            run("docker", "volume", "rm", external, borrowed, *([protected] if protected else []), check=False)

    def test_make_aggregate_without_display_skips_desktop_before_its_library_prerequisites(self):
        # Exercise the real public Make DAG with a controlled task boundary;
        # SDK/browser behavior is covered separately by packaged consumers.
        write_fixture(self.root, apps=("web", "desktop"), packages=("desktop-only",))
        package = self.root / "apps/desktop/package.json"
        native = json.loads(package.read_text())
        native["dependencies"] = {"devkit-test-desktop-only": "workspace:*"}
        package.write_text(json.dumps(native))
        accept_runtime(self.root, native=True, package_profiles={"apps/web": "web", "apps/desktop": "electron"})
        loader = self.base / "dag-probe.sh"
        loader.write_text('printf "%s:%s\\n" "$DEVKIT_TARGET_COMPONENT" "$1"\ncase "$DEVKIT_TARGET_COMPONENT:$1" in packages/desktop-only:build) exit 42 ;; apps/desktop:dev) exit 98 ;; esac\n')
        override = "devkit_loader=" + str(loader)
        environment = dict(env(), DISPLAY="")
        aggregate = self.make("up", override, env=environment)
        self.assertIn("skipping Electron app desktop", aggregate.stderr)
        self.assertIn("apps/web:dev", aggregate.stdout)
        self.assertNotIn("packages/desktop-only", aggregate.stdout)
        for args in [("up", "app=desktop"), ("dev-desktop",), ("up", "headless=1")]:
            selected = self.make(*args, override, env=environment, check=False)
            self.assertNotEqual(selected.returncode, 0)
            self.assertIn("42", selected.stderr)
            self.assertIn("packages/desktop-only:build", selected.stdout)
        # CLI override of DEVKIT_REGISTERED_APPS cannot spoof file-origin projection.
        spoofed = self.make("up", "DEVKIT_REGISTERED_APPS=desktop", override, env=environment, check=False)
        self.assertNotIn("packages/desktop-only:build", spoofed.stdout)
        # A real single-app desktop projection runs desktop without DISPLAY.
        projection = self.root / ".devkit/project.mk"
        original_projection = projection.read_text()
        try:
            projection.write_text(original_projection.replace(
                "DEVKIT_REGISTERED_APPS := desktop web", "DEVKIT_REGISTERED_APPS := desktop"
            ).replace(
                "DEVKIT_REGISTERED_APPS := web desktop", "DEVKIT_REGISTERED_APPS := desktop"
            ))
            single = self.make("up", override, env=environment, check=False)
            self.assertNotEqual(single.returncode, 0)
            self.assertIn("42", single.stderr)
            self.assertIn("packages/desktop-only:build", single.stdout)
        finally:
            projection.write_text(original_projection)

    def preview_fixture(self):
        write_fixture(self.root)
        accept_runtime(self.root, package_profiles={"apps/main": "web"})
        labels = {LABEL: self.token}
        service = {"image": "${DEVKIT_NODE_IMAGE:?}", "command": ["node", "-e",
            "require('node:http').createServer((q,s)=>s.end(require('node:fs').readFileSync(process.env.DEVKIT_PREVIEW_HOSTS_FILE))).listen(8888,'0.0.0.0')"],
            "ports": [{"target": 8888, "published": "0", "host_ip": "127.0.0.1"}],
            "volumes": [{"type": "bind", "source": str(self.root), "target": "/workspace", "read_only": True}],
            "labels": labels}
        (self.root / "compose.yaml").write_text(json.dumps({"services": {"main": service}, "networks": {"default": {"labels": labels}}}))
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        self.resources.append(project + "-main-1")
        self.projects.append((project, self.root, "unused-" + self.token))
        return service, project

    def test_preview_metadata_is_literal_readonly_and_status_uses_applied_snapshot(self):
        service, project = self.preview_fixture()
        (self.root / "preview.env").write_text("DEVKIT_ALLOWED_HOSTS=from-file.example.test\n")
        (self.root / "preview-config.txt").write_text("fixture config")
        (self.root / "preview-secret.txt").write_text("fixture secret")
        spec = json.loads((self.root / "compose.yaml").read_text())
        spec["configs"] = {"sample-config": {"file": "preview-config.txt"}}
        spec["secrets"] = {"sample-secret": {"file": "preview-secret.txt"}}
        spec["services"]["main"]["configs"] = [{"source": "sample-config", "target": "preview-config"}]
        spec["services"]["main"]["secrets"] = [{"source": "sample-secret", "target": "preview-secret"}]
        spec["services"]["main"]["env_file"] = [str(self.root / "preview.env")]
        spec["services"]["main"]["environment"] = {"DEVKIT_PREVIEW_HOSTS": "stale.invalid.test"}
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}-{service}-{branch}.example.test/path?q=$literal", DEVKIT_ALLOWED_HOSTS="from-host.example.test", VITE_ALLOWED_HOSTS="extra.example.test")
        self.make("setup", env=environment)
        launched = self.make("up", "app=main", env=environment)
        receipt = json.loads((self.root / ".devkit/state/ports.json").read_text())
        file = receipt["previewFiles"][0]
        port = receipt["groups"][0]["first"]
        self.assertIn(f"https://{port}-main-checkout-with-space.example.test/path?q=$literal", launched.stdout)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}", timeout=3) as response:
            document = json.load(response)
        self.assertEqual(document, {"schemaVersion": 1, "service": "main", "hosts": [f"{port}-main-checkout-with-space.example.test"]})
        actual = container(project + "-main-1")
        self.assertIn("DEVKIT_ALLOWED_HOSTS=from-file.example.test", actual["Config"]["Env"])
        self.assertIn("VITE_ALLOWED_HOSTS=extra.example.test", actual["Config"]["Env"])
        self.assertNotIn("DEVKIT_ALLOWED_HOSTS=from-host.example.test", actual["Config"]["Env"])
        self.assertIn("DEVKIT_PREVIEW_HOSTS=", actual["Config"]["Env"])
        self.assertNotIn("DEVKIT_PREVIEW_HOSTS=stale.invalid.test", actual["Config"]["Env"])
        mount = next(m for m in actual["Mounts"] if m["Destination"] == file["slot"])
        self.assertFalse(mount["RW"])
        actual_mounts = {m["Destination"]: m for m in actual["Mounts"]}
        self.assertFalse(actual_mounts["/preview-config"]["RW"])
        self.assertFalse(actual_mounts["/run/secrets/preview-secret"]["RW"])
        self.assertEqual(actual["Image"], receipt["deployments"][receipt["serviceDesired"]["main"]]["images"]["main"])
        status = run(str(ENGINE), "status", str(self.root), "--json", env=environment)
        status = json.loads(status.stdout)["result"]["services"][0]
        self.assertTrue(status["metadataVerified"])
        self.assertFalse(status["pendingRestart"])
        ignored = dict(environment, DEVKIT_ALLOWED_HOSTS="new-host.example.test")
        forwarded = dict(environment, VITE_ALLOWED_HOSTS="extra-new.example.test")
        for selected, pending in [(ignored, False), (forwarded, True)]:
            status = json.loads(run(str(ENGINE), "status", str(self.root), "--json", env=selected).stdout)["result"]["services"][0]
            self.assertEqual(status["pendingRestart"], pending)
        changed = dict(environment, DEVKIT_PREVIEW_URL_TEMPLATE="https://new-{port}.example.test")
        status = json.loads(run(str(ENGINE), "status", str(self.root), "--json", env=changed).stdout)["result"]["services"][0]
        self.assertTrue(status["pendingRestart"])
        self.assertIn("-main-", status["previewUrls"][0])
        self.assertIn(".example.test", self.make("status", env=environment).stdout)
        self.assertEqual(json.loads((self.root / ".devkit/state/stand.active").read_text())["inspections"], {})
        self.make("up", "app=main", env=environment)
        self.assertEqual(container(project + "-main-1")["Id"], actual["Id"])
        repeated = json.loads((self.root / ".devkit/state/ports.json").read_text())
        self.assertEqual(repeated["deployments"][repeated["serviceDesired"]["main"]]["files"][0], file)
        self.make("down", env=environment)
        self.assertTrue(Path(file["source"]).exists())
        self.make("down", "cleanup=1", env=environment)
        self.assertFalse(Path(file["source"]).exists())

    def test_preview_fallback_masks_only_proved_rw_tmpfs_and_pins_recursive_provider_images(self):
        service, project = self.preview_fixture()
        labels = {LABEL: self.token}
        tag = "devkit-preview-cache-" + self.token
        self.images.append(tag)
        (self.root / "Dockerfile").write_text("FROM " + IMAGE + "\nLABEL " + LABEL + "=" + self.token + "\n")
        service["image"] = tag
        service["build"] = {"context": str(self.root)}
        spec = json.loads((self.root / "compose.yaml").read_text())
        service["volumes_from"] = ["provider:ro"]
        spec["services"]["main"] = service
        spec["services"]["provider"] = {"image": IMAGE, "command": ["node", "-e", "setInterval(()=>{},1000)"],
            "volumes": [{"type": "bind", "source": str(self.root), "target": "/run", "read_only": True}], "volumes_from": ["nested:ro"], "labels": labels}
        spec["services"]["nested"] = {"image": IMAGE, "command": ["node", "-e", "setInterval(()=>{},1000)"], "labels": labels}
        self.resources.extend([project + "-provider-1", project + "-nested-1"])
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")
        self.make("setup", env=environment)
        self.make("up", "app=main", env=environment)
        receipt = json.loads((self.root / ".devkit/state/ports.json").read_text())
        self.assertEqual(receipt["previewFiles"][0]["slot"], "/devkit/preview-hosts.json")
        applied = receipt["deployments"][receipt["serviceDesired"]["main"]]
        self.assertEqual(set(applied["images"]), {"main", "provider", "nested"})
        for name in applied["images"]:
            self.assertEqual(container(project + "-" + name + "-1")["Image"], applied["images"][name])
        (self.root / "Dockerfile").write_text("FROM " + IMAGE + "\nRUN exit 73\n")
        self.make("up", "app=main", env=environment)
        self.make("down", env=environment)
        # A deeper writable tmpfs masks the unsafe outer source ancestry.
        service.pop("volumes_from")
        (self.root / "devkit").mkdir()
        service["volumes"].extend([{"type": "bind", "source": str(self.root), "target": "/run", "read_only": True}, {"type": "tmpfs", "target": "/run/devkit"}])
        spec["services"] = {"main": service}
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        self.make("up", "app=main", env=environment)
        receipt = json.loads((self.root / ".devkit/state/ports.json").read_text())
        applied = receipt["deployments"][receipt["serviceDesired"]["main"]]
        self.assertEqual(applied["files"][0]["slot"], "/run/devkit/preview-hosts.json")
        self.make("down", "cleanup=1", env=environment)
        run("docker", "image", "rm", tag)

    def test_preview_inherits_mountpoints_without_provider_tmpfs_or_devices(self):
        service, project = self.preview_fixture()
        labels = {LABEL: self.token}
        source = self.base / "provider source"
        (source / "devkit").mkdir(parents=True)
        (source / "devkit/marker").write_text("preserve source and metadata\n")

        def snapshot():
            result = {}
            for path in [source, *sorted(source.rglob("*"))]:
                stat = path.lstat()
                result[str(path.relative_to(source))] = (
                    stat.st_mode, stat.st_uid, stat.st_gid, stat.st_size,
                    stat.st_mtime_ns, stat.st_ctime_ns,
                    path.read_bytes() if path.is_file() else None,
                )
            return result

        before = snapshot()
        service["volumes_from"] = ["middle:rw"]
        service["depends_on"] = {"middle": {"condition": "service_completed_successfully"}}
        provider = {"image": IMAGE, "command": ["true"], "labels": labels,
                    "volumes": [{"type": "bind", "source": str(source), "target": "/run"}],
                    "devices": ["/dev/null:/devkit"]}
        middle = {"image": IMAGE, "command": ["true"], "labels": labels,
                  "volumes_from": ["provider:rw"],
                  "depends_on": {"provider": {"condition": "service_completed_successfully"}}}
        self.resources.extend([project + "-provider-1", project + "-middle-1"])
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")

        def discard_inspectors(owner, intents):
            # Dispose of this test's stopped image-only fixtures after tearDown.
            # This does not stand in for a successful public cleanup receipt.
            for intent in intents.values():
                for helper in intent["helpers"].values():
                    actual = container(helper["name"])
                    if actual is None:
                        continue
                    labels = actual["Config"]["Labels"]
                    self.assertEqual(labels["io.docouno.devkit.inspection"], helper["token"])
                    self.assertEqual(labels["io.docouno.devkit.inspection-role"], helper["role"])
                    self.assertEqual(labels["io.docouno.devkit.inspection-owner"], owner)
                    if helper["observed"]:
                        self.assertEqual(actual["Id"], helper["observed"]["id"])
                    self.assertEqual(actual["State"]["Pid"], 0)
                    self.assertEqual(actual["Mounts"], [])
                    run("docker", "rm", "--force", actual["Id"])

        for form in ("service", "volume"):
            with self.subTest(form=form):
                current = json.loads(json.dumps(provider))
                if form == "service":
                    current["tmpfs"] = ["/run/devkit:rw"]
                else:
                    current["volumes"].append({"type": "tmpfs", "target": "/run/devkit"})
                spec = {"services": {"main": service, "middle": middle, "provider": current},
                        "networks": {"default": {"labels": labels}}}
                (self.root / "compose.yaml").write_text(json.dumps(spec))
                self.make("setup", env=environment)
                launched = self.make("up", "app=main", env=environment, check=False)
                active = self.root / ".devkit/state/stand.active"
                ledger = json.loads(active.read_text())
                self.addCleanup(discard_inspectors, ledger["owner"]["key"], ledger["inspections"])
                receipt = json.loads((self.root / ".devkit/state/ports.json").read_text())
                self.assertEqual(receipt["previewFiles"][0]["slot"], "/devkit/preview-hosts.json")
                actual = container(project + "-main-1")
                if launched.returncode:
                    # Some Engine mount representations reject volume-syntax
                    # tmpfs inheritance. Compare with Docker itself; the proof
                    # must still choose the fallback and preserve the source.
                    self.assertEqual(form, "volume", launched.stderr)
                    self.assertIn("no such volume", launched.stderr)
                    control = self.owned_name()
                    native = run("docker", "create", "--name", control, "--label", f"{LABEL}={self.token}",
                                 "--volumes-from", project + "-provider-1", IMAGE, "true", check=False)
                    self.assertNotEqual(native.returncode, 0)
                    self.assertIn("no such volume", native.stderr)
                    self.assertIsNone(actual)
                else:
                    self.assertIsNotNone(actual)
                    self.assertFalse(actual["HostConfig"].get("Tmpfs"))
                    self.assertFalse(actual["HostConfig"].get("Devices"))
                self.assertEqual(snapshot(), before)
                if launched.returncode:
                    ports = self.root / ".devkit/state/ports.json"
                    saved = ports.read_bytes()
                    refused = self.make("down", "cleanup=1", env=environment, check=False)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("incomplete daemon outcomes", refused.stderr)
                    self.assertEqual(ports.read_bytes(), saved)
                    self.assertTrue(json.loads(saved)["possibleActors"])
                    retained = json.loads(active.read_text())
                    self.assertFalse(retained["launch"]["daemonFinished"])
                    self.assertTrue(retained["inspections"])
                    for intent in retained["inspections"].values():
                        for helper in intent["helpers"].values():
                            actual = container(helper["name"])
                            self.assertIsNotNone(actual, "Unknown main outcome lost its image pin")
                            self.assertEqual(actual["Id"], helper["observed"]["id"])
                else:
                    self.make("down", "cleanup=1", env=environment)
                self.assertEqual(snapshot(), before)

    def test_preview_cancellation_tracks_delayed_daemon_create_and_anonymous_volumes(self):
        service, project = self.preview_fixture()
        tag = "devkit-inspection-delay-" + self.token
        self.images.append(tag)
        (self.root / "Dockerfile").write_text(
            "FROM " + IMAGE + "\nVOLUME /inspection-data\nLABEL " + LABEL + "=" + self.token + "\n")
        run("docker", "build", "--tag", tag, str(self.root), timeout=60)
        service["image"] = tag
        spec = json.loads((self.root / "compose.yaml").read_text())
        spec["services"]["main"] = service
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")
        self.make("setup", env=environment)
        for delayed_beyond_window in (False, True):
            with self.subTest(retained=delayed_beyond_window):
                proxy = DelayedInspectionCreate(self.base / "daemon.sock")
                proc = None
                helper_name = None
                try:
                    with proxy:
                        selected = dict(environment, DOCKER_HOST="unix://" + str(proxy.path))
                        proc = subprocess.Popen(
                            [str(ENGINE), "task", "dev", "--root", str(self.root), "--app", "main"],
                            env=selected, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, start_new_session=True,
                        )
                        self.assertTrue(proxy.accepted.wait(20), "The real helper create request never reached the daemon barrier")
                        active = self.root / ".devkit/state/stand.active"
                        ledger = json.loads(active.read_text())
                        intent = next(iter(ledger["inspections"].values()))
                        helper_name = intent["helpers"]["main"]["name"]
                        if not delayed_beyond_window:
                            threading.Timer(.15, proxy.release.set).start()
                        os.kill(proc.pid, signal.SIGTERM)
                        stdout, stderr = proc.communicate(timeout=15)
                        self.assertEqual(proc.returncode, 143, stdout + stderr)
                        if delayed_beyond_window:
                            # A still-accepted request is unknown, not an empty stand.
                            ledger = json.loads(active.read_text())
                            self.assertTrue(ledger["inspections"])
                            self.assertTrue(json.loads((self.root / ".devkit/state/ports.json").read_text())["possibleActors"])
                            refused = self.make("down", "cleanup=1", env=selected, check=False)
                            self.assertNotEqual(refused.returncode, 0)
                            self.assertIn("incomplete daemon outcomes", refused.stderr)
                            self.assertTrue(json.loads(active.read_text())["inspections"])
                            proxy.release.set()
                            self.assertTrue(proxy.completed.wait(10))
                            actual = container(helper_name)
                            self.assertIsNotNone(actual)
                            self.assertEqual(actual["State"]["Pid"], 0)
                            self.assertEqual(actual["Config"]["Labels"]["io.docouno.devkit.inspection"], proxy.record["labels"]["io.docouno.devkit.inspection"])
                            volumes = [mount["Name"] for mount in actual["Mounts"] if mount["Type"] == "volume"]
                            self.assertTrue(volumes)
                            self.make("down", "cleanup=1", env=selected)
                            self.assertIsNone(container(helper_name))
                            for volume in volumes:
                                self.assertNotEqual(run("docker", "volume", "inspect", volume, check=False).returncode, 0)
                        else:
                            self.assertTrue(proxy.completed.wait(10))
                            self.assertIsNone(container(helper_name), "Late helper survived controlled cancellation")
                            self.assertEqual(json.loads(active.read_text())["inspections"], {})
                            self.assertFalse(json.loads((self.root / ".devkit/state/ports.json").read_text())["possibleActors"])
                            denied = self.base / "cancel-cleanup-bin"
                            denied.mkdir()
                            trace = self.base / "cancel-cleanup-docker"
                            (denied / "docker").write_text('#!/bin/sh\nprintf docker >> "$CLEANUP_DOCKER_TRACE"\nexit 97\n')
                            (denied / "docker").chmod(0o755)
                            no_docker = dict(environment, PATH=str(denied) + os.pathsep + environment["PATH"], CLEANUP_DOCKER_TRACE=str(trace))
                            self.make("down", "cleanup=1", env=no_docker)
                            observed = json.loads(self.make("info", "json=1", env=no_docker).stdout)["result"]
                            self.assertEqual(observed["standState"], "stopped")
                            self.assertFalse(trace.exists())
                finally:
                    proxy.release.set()
                    if proc is not None and proc.poll() is None:
                        os.kill(proc.pid, signal.SIGTERM)
                        proc.communicate(timeout=15)
                    helpers = {helper_name: proxy.record["labels"]} if helper_name else {}
                    active = self.root / ".devkit/state/stand.active"
                    if active.exists():
                        ledger = json.loads(active.read_text())
                        for intent in ledger["inspections"].values():
                            for helper in intent["helpers"].values():
                                helpers[helper["name"]] = {
                                    "io.docouno.devkit.inspection": helper["token"],
                                    "io.docouno.devkit.inspection-role": helper["role"],
                                    "io.docouno.devkit.inspection-owner": ledger["owner"]["key"],
                                }
                    for name, expected in helpers.items():
                        actual = container(name)
                        if actual is None:
                            continue
                        for key, value in expected.items():
                            if key.startswith("io.docouno.devkit.inspection"):
                                self.assertEqual(actual["Config"]["Labels"][key], value)
                        self.assertEqual(actual["State"]["Pid"], 0)
                        run("docker", "rm", "--force", "--volumes", actual["Id"])

    def test_stand_status_and_cleanup_follow_history_after_library_only_delivery(self):
        _, project = self.preview_fixture()
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")
        self.make("setup", env=environment)
        self.make("up", "app=main", env=environment)
        original = container(project + "-main-1")
        self.assertTrue(original["State"]["Running"])
        # Model delivery of a different accepted Git tree, preserving ignored state.
        (self.root / "packages").mkdir()
        (self.root / "apps/main").rename(self.root / "packages/main")
        (self.root / "compose.yaml").unlink()
        accept_runtime(self.root, native=True, package_profiles={"packages/main": "ts-library"})
        status = json.loads(run(str(ENGINE), "status", str(self.root), "--json", env=environment).stdout)["result"]
        self.assertEqual(len(status["services"]), 1)
        self.assertEqual(status["services"][0]["service"], "main")
        self.assertEqual(status["services"][0]["state"], "running")
        unverified = json.loads(self.make("status", "json=1", env=environment).stdout)["result"]
        self.assertEqual(unverified["standState"], "unknown")
        self.assertFalse(unverified["standPorts"])
        active = self.root / ".devkit/state/stand.active"
        saved = active.read_bytes()
        ledger = json.loads(saved)
        ledger.update(launchPending=True, launchFinished=False)
        active.write_text(json.dumps(ledger))
        refused = self.make("down", "cleanup=1", env=environment, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("creator has no terminal receipt", refused.stderr)
        self.assertTrue(container(original["Id"])["State"]["Running"])
        self.assertTrue(json.loads((self.root / ".devkit/state/ports.json").read_text())["possibleActors"])
        active.write_bytes(saved)
        self.make("down", "cleanup=1", env=environment)
        self.assertIsNone(container(original["Id"]))
        self.assertFalse((self.root / ".devkit/state/ports.json").exists())

    def test_main_creator_cancellation_retains_the_complete_daemon_outcome_set(self):
        service, project = self.preview_fixture()
        service["network_mode"] = "bridge"
        service["deploy"] = {"replicas": 2}
        (self.root / "compose.yaml").write_text(json.dumps({"services": {"main": service}}))
        self.resources.append(project + "-main-2")
        environment = env()
        self.make("setup", env=environment)
        for preview, beyond_window in ((False, False), (False, True), (True, True)):
            with self.subTest(preview=preview, retained=beyond_window):
                selected = dict(environment)
                before_ids = set()
                replicas = 1 if preview else 2
                service["deploy"]["replicas"] = replicas
                (self.root / "compose.yaml").write_text(json.dumps({"services": {"main": service}}))
                proxy = DelayedInspectionCreate(self.base / "main.sock", creator="main")
                proc = None
                try:
                    with proxy:
                        fault = dict(selected, DOCKER_HOST="unix://" + str(proxy.path))
                        if preview:
                            proxy.armed.clear()
                            self.make("up", "app=main", env=fault)
                            proxy.armed.set()
                            before_ids = {container(project + "-main-1")["Id"]}
                            fault["DEVKIT_PREVIEW_URL_TEMPLATE"] = "https://{port}.example.test"
                        proc = subprocess.Popen([str(ENGINE), "task", "dev", "--root", str(self.root), "--app", "main"],
                                                env=fault, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
                        self.assertTrue(proxy.accepted.wait(20), "Main create never reached the daemon barrier")
                        held = urllib.parse.parse_qs(urllib.parse.urlsplit(proxy.record["path"]).query)["name"][0]
                        peer = project + "-main-" + ("2" if held.endswith("-1") else "1") if replicas == 2 else None
                        if peer:
                            deadline = time.monotonic() + 5
                            while container(peer) is None and time.monotonic() < deadline:
                                time.sleep(.05)
                            self.assertIsNotNone(container(peer), "The other planned replica was never created")
                        active = self.root / ".devkit/state/stand.active"
                        ports = self.root / ".devkit/state/ports.json"
                        if not beyond_window:
                            threading.Timer(.15, proxy.release.set).start()
                        os.kill(proc.pid, signal.SIGTERM)
                        stdout, stderr = proc.communicate(timeout=15)
                        self.assertEqual(proc.returncode, 143, stdout + stderr)
                        ledger = json.loads(active.read_text())
                        self.assertTrue(ledger["launchFinished"])
                        self.assertEqual(ledger["launch"]["expected"], {"main": replicas})
                        self.assertEqual(set(ledger["launch"]["before"]), before_ids)
                        self.assertTrue(all(exact not in before_ids for rows in ledger["launch"]["observed"].values() for exact in rows.values()))
                        if beyond_window:
                            self.assertFalse(ledger["launch"]["daemonFinished"])
                            self.assertTrue(json.loads(ports.read_text())["possibleActors"])
                            before = ports.read_bytes()
                            saved_actors = active.read_bytes()
                            active.unlink()
                            try:
                                refused = self.make("down", env=fault, check=False)
                                self.assertNotEqual(refused.returncode, 0)
                                self.assertIn("Stand actor history is missing", refused.stderr)
                                self.assertFalse(proxy.completed.is_set())
                            finally:
                                active.write_bytes(saved_actors)
                            refused = self.make("down", "cleanup=1", env=fault, check=False)
                            self.assertNotEqual(refused.returncode, 0)
                            self.assertIn("incomplete daemon outcomes", refused.stderr)
                            self.assertEqual(ports.read_bytes(), before)
                            if peer:
                                self.assertIsNotNone(container(peer))
                            if preview:
                                self.assertTrue(json.loads(active.read_text())["inspections"], "Image pins were released before the main daemon outcome")
                            proxy.release.set()
                            self.assertTrue(proxy.completed.wait(10))
                        else:
                            self.assertTrue(ledger["launch"]["daemonFinished"])
                        self.assertEqual(proxy.record["status"], 201)
                        self.assertIsNotNone(container(proxy.record["reply"]["Id"]))
                        self.make("down", "cleanup=1", env=fault)
                    self.assertIsNone(container(held))
                    if peer:
                        self.assertIsNone(container(peer))
                    self.assertFalse(active.exists())
                    self.assertFalse(ports.exists())
                finally:
                    proxy.release.set()
                    if proc is not None and proc.poll() is None:
                        os.kill(proc.pid, signal.SIGTERM)
                        proc.communicate(timeout=15)
                    active = self.root / ".devkit/state/stand.active"
                    if active.exists():
                        ledger = json.loads(active.read_text())
                        for intent in ledger["inspections"].values():
                            for helper in intent["helpers"].values():
                                actual = container(helper["name"])
                                if actual is not None:
                                    labels = actual["Config"]["Labels"]
                                    self.assertEqual(labels["io.docouno.devkit.inspection"], helper["token"])
                                    self.assertEqual(labels["io.docouno.devkit.inspection-owner"], ledger["owner"]["key"])
                                    self.assertEqual(actual["State"]["Pid"], 0)
                                    run("docker", "rm", "--force", "--volumes", actual["Id"])
                    # Compose may leave replacement containers under temporary
                    # names. Test teardown uses only this fixture's exact labels.
                    remnants = run("docker", "ps", "--all", "--quiet", "--no-trunc", "--filter",
                                   "label=" + LABEL + "=" + self.token, "--filter",
                                   "label=com.docker.compose.project=" + project).stdout.split()
                    for exact in remnants:
                        actual = container(exact)
                        self.assertEqual(actual["Config"]["Labels"][LABEL], self.token)
                        self.assertEqual(actual["Config"]["Labels"]["com.docker.compose.project"], project)
                        run("docker", "rm", "--force", exact)

    def test_repeated_successful_up_keeps_unchanged_container_identity(self):
        _, project = self.preview_fixture()
        self.make("setup")
        self.make("up", "app=main")
        before = container(project + "-main-1")["Id"]
        self.make("up", "app=main")
        self.assertEqual(container(project + "-main-1")["Id"], before)
        self.make("down", "cleanup=1")

    def test_image_external_and_retained_metadata_reads_obey_deadlines(self):
        service, project = self.preview_fixture()
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")
        self.make("setup", env=environment)
        external = self.owned_name()
        run("docker", "create", "--name", external, "--label", f"{LABEL}={self.token}", IMAGE, "true")
        for query in ("image", "retained", "external"):
            with self.subTest(query=query):
                current = json.loads(json.dumps(service))
                if query == "external":
                    current["volumes_from"] = ["container:" + external + ":ro"]
                (self.root / "compose.yaml").write_text(json.dumps({"services": {"main": current}, "networks": {"default": {"labels": {LABEL: self.token}}}}))
                proxy = DelayedInspectionCreate(self.base / "metadata.sock", stalled_query=query, project=project, external=external)
                proc = None
                try:
                    with proxy:
                        selected = dict(environment, DOCKER_HOST="unix://" + str(proxy.path))
                        proc = subprocess.Popen([str(ENGINE), "task", "dev", "--root", str(self.root), "--app", "main"],
                                                env=selected, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
                        self.assertTrue(proxy.accepted.wait(20), "The selective daemon metadata query was never reached")
                        started = time.monotonic()
                        stdout, stderr = proc.communicate(timeout=8)
                        self.assertLess(time.monotonic() - started, 7)
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertIn("deadline", stderr)
                        self.assertIsNone(container(project + "-main-1"), stdout + stderr)
                        self.assertFalse(proxy.completed.is_set(), "The response was released before the native deadline")
                        proxy.release.set()
                        self.make("down", "cleanup=1", env=selected)
                    owner = proxy.record.get("labels", {}).get("io.docouno.devkit.inspection-owner")
                    if owner:
                        self.assertEqual(run("docker", "ps", "--all", "--filter",
                                             "label=io.docouno.devkit.inspection-owner=" + owner,
                                             "--format", "{{.ID}}").stdout.strip(), "")
                    self.assertIsNotNone(container(external), "Foreign provider was removed by metadata recovery")
                finally:
                    proxy.release.set()
                    if proc is not None and proc.poll() is None:
                        os.kill(proc.pid, signal.SIGTERM)
                        proc.communicate(timeout=15)
                    active = self.root / ".devkit/state/stand.active"
                    if active.exists():
                        ledger = json.loads(active.read_text())
                        for intent in ledger["inspections"].values():
                            for helper in intent["helpers"].values():
                                actual = container(helper["name"])
                                if actual is not None:
                                    labels = actual["Config"]["Labels"]
                                    self.assertEqual(labels["io.docouno.devkit.inspection"], helper["token"])
                                    self.assertEqual(labels["io.docouno.devkit.inspection-role"], helper["role"])
                                    self.assertEqual(labels["io.docouno.devkit.inspection-owner"], ledger["owner"]["key"])
                                    self.assertEqual(actual["State"]["Pid"], 0)
                                    run("docker", "rm", "--force", "--volumes", actual["Id"])

    def test_managed_api_defaults_override_image_bind_environment(self):
        write_fixture(self.root)
        state_path = self.root / ".devkit/manifest.json"
        state = json.loads(state_path.read_text())
        state["components"]["apps/main"]["development"]["owner"] = "managed"
        state_path.write_text(json.dumps(state))
        accept_runtime(self.root)
        tag = "devkit-api-bind-" + self.token
        self.images.append(tag)
        dockerfile = self.root / "Dockerfile"
        dockerfile.write_text("FROM " + IMAGE + "\nENV HOST=127.0.0.1 PORT=9000\nLABEL " + LABEL + "=" + self.token + "\n")
        run("docker", "build", "--tag", tag, str(self.root), timeout=60)
        labels = {LABEL: self.token}
        spec = {"services": {"main": {"image": tag, "labels": labels, "command": ["node", "-e", "require('node:http').createServer((q,s)=>s.end('bound')).listen(Number(process.env.PORT),process.env.HOST)"]}}, "networks": {"default": {"labels": labels}}}
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        self.resources.append(project + "-main-1")
        self.projects.append((project, self.root, "unused-" + self.token))
        try:
            self.make("setup")
            self.make("up", "app=main")
            actual = container(project + "-main-1")
            self.assertIn("HOST=0.0.0.0", actual["Config"]["Env"])
            self.assertIn("PORT=8080", actual["Config"]["Env"])
            port = actual["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"]
            with urllib.request.urlopen("http://127.0.0.1:" + port, timeout=3) as response:
                self.assertEqual(response.read(), b"bound")
            self.make("down")
            (self.root / "user.env").write_text("PORT=8081\n")
            spec["services"]["main"].update({"env_file": ["user.env"], "ports": ["127.0.0.1::8081"]})
            (self.root / "compose.yaml").write_text(json.dumps(spec))
            self.make("up", "app=main")
            actual = container(project + "-main-1")
            self.assertIn("HOST=0.0.0.0", actual["Config"]["Env"])
            self.assertIn("PORT=8081", actual["Config"]["Env"])
            port = actual["NetworkSettings"]["Ports"]["8081/tcp"][0]["HostPort"]
            with urllib.request.urlopen("http://127.0.0.1:" + port, timeout=3) as response:
                self.assertEqual(response.read(), b"bound")
            self.make("down", "cleanup=1")
        finally:
            run("docker", "image", "rm", tag, check=False)

    def test_preview_acquisition_failure_can_retry_and_ignores_backend_namespace(self):
        frontend, project = self.preview_fixture()
        tag = "devkit-preview-acquisition-" + self.token
        self.images.append(tag)
        frontend.update({"image": tag, "build": {"context": "."}, "depends_on": ["helper"]})
        spec = json.loads((self.root / "compose.yaml").read_text())
        self.images.append(project + "-helper")
        spec["services"].update({"main": frontend, "helper": {
            "build": {"context": ".", "dockerfile_inline": f"FROM {IMAGE}\nLABEL {LABEL}={self.token}\n"},
            "platform": "linux/" + linux_arch(), "labels": {LABEL: self.token},
            "command": ["node", "-e", "require('node:http').createServer((q,s)=>s.end('helper')).listen(3001,'0.0.0.0')"],
            "ports": ["127.0.0.1::3001"], "environment": {"DEVKIT_SERVICE": "helper"},
        }})
        self.resources.append(project + "-helper-1")
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        dockerfile = self.root / "Dockerfile"
        dockerfile.write_text("FROM " + IMAGE + "\nINVALID_DOCKERFILE_INSTRUCTION\n")
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")
        self.make("setup", env=environment)
        failed = self.make("up", "app=main", env=environment, check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Image-only Compose acquisition", failed.stderr)
        self.assertFalse((self.root / ".devkit/state/stand.active").exists())
        self.assertIsNone(container(project + "-main-1"))
        dockerfile.write_text("FROM " + IMAGE + "\nLABEL " + LABEL + "=" + self.token + "\n")
        invalid = dict(environment, DEVKIT_PREVIEW_URL_TEMPLATE="https://" + "a" * 57 + "-{service}.example.test")
        refused = self.make("up", "app=main", env=invalid, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Invalid preview URL for helper", refused.stderr)
        self.assertIsNone(container(project + "-helper-1"))
        launched = self.make("up", "app=main", env=environment)
        self.assertIn("Preview helper: https://", launched.stdout)
        receipt = json.loads((self.root / ".devkit/state/ports.json").read_text())
        self.assertEqual(set(receipt["deployments"][receipt["serviceDesired"]["main"]]["images"]), {"main"})
        helper = container(project + "-helper-1")
        self.assertTrue(helper["State"]["Running"])
        changed = dict(environment, DEVKIT_PREVIEW_URL_TEMPLATE="https://new-{port}.example.test")
        self.make("up", "app=main", env=changed)
        self.assertEqual(container(project + "-helper-1")["Id"], helper["Id"])
        status = json.loads(run(str(ENGINE), "status", str(self.root), "--json", env=changed).stdout)["result"]
        backend = next(service for service in status["services"] if service["service"] == "helper")
        self.assertFalse(backend["pendingRestart"])
        self.assertTrue(backend["previewUrls"][0].startswith("https://new-"))
        self.make("down", "cleanup=1", env=environment)

    def test_preview_image_symlinks_fail_before_actual_launch_or_claims(self):
        service, project = self.preview_fixture()
        (self.root / "Dockerfile").write_text("FROM " + IMAGE + "\nRUN rm -rf /run /devkit && ln -s /workspace /run && ln -s /workspace /devkit\n")
        service["build"] = {"context": str(self.root)}
        service["image"] = "devkit-preview-proof-" + self.token
        spec = json.loads((self.root / "compose.yaml").read_text())
        spec["services"]["main"] = service
        (self.root / "compose.yaml").write_text(json.dumps(spec))
        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}.example.test")
        self.make("setup", env=environment)
        try:
            result = self.make("up", "app=main", env=environment, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("No provably safe", result.stderr)
            self.assertIsNone(container(project + "-main-1"))
            registry = self.base / "cache/port-leases.json"
            if registry.exists():
                self.assertEqual(json.loads(registry.read_text())["claims"], [])
            self.assertEqual(json.loads((self.root / ".devkit/state/stand.active").read_text())["inspections"], {})
            denied = self.base / "docker-denied"
            denied.mkdir()
            trace = self.base / "unexpected-preflight-cleanup-docker"
            (denied / "docker").write_text("#!/bin/sh\nprintf docker >> \"$CLEANUP_DOCKER_TRACE\"\nexit 97\n")
            (denied / "docker").chmod(0o755)
            unavailable = dict(environment, PATH=str(denied) + os.pathsep + environment["PATH"], CLEANUP_DOCKER_TRACE=str(trace))
            self.make("down", "cleanup=1", env=unavailable)
            self.assertFalse(trace.exists(), "completed empty preflight still required Docker")
        finally:
            run("docker", "image", "rm", service["image"], check=False)

    def test_actual_bind_race_retries_only_the_automatic_endpoint(self):
        write_fixture(self.root)
        labels = {LABEL: self.token}
        (self.root / "compose.yaml").write_text(json.dumps({"services": {"main": {
            "image": "${DEVKIT_NODE_IMAGE:?}", "command": ["node", "-e",
                "require('node:http').createServer((q,s)=>s.end('ok')).listen(3000,'0.0.0.0')"],
            "ports": [{"target": 3000, "published": "0", "host_ip": "127.0.0.1"}],
            "labels": labels}}, "networks": {"default": {"labels": labels}}}))
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        service = project + "-main-1"
        helper = self.owned_name()
        self.resources.append(service)
        self.projects.append((project, self.root, "unused-" + self.token))
        wrapper = self.base / "race-bin"
        wrapper.mkdir()
        executable = wrapper / "docker"
        executable.write_text(r"""#!/bin/sh
set -eu
if [ "$1" = compose ] && [ ! -f "$RACE_MARKER" ]; then
  start=0
  previous=
  for arg in "$@"; do
    [ "$arg" != start ] || start=1
    if [ "$previous" = --file ]; then
      case "$arg" in *compose.stand.yaml) RACE_OVERLAY=$arg; export RACE_OVERLAY ;; esac
    fi
    previous=$arg
  done
  if [ "$start" = 1 ]; then
    python3 - <<'PYRACE'
import json, os, subprocess
from pathlib import Path
rows = Path(os.environ['RACE_OVERLAY']).read_text().splitlines()
ports = json.loads(next(row.split('ports: !override ', 1)[1] for row in rows if 'ports: !override ' in row))
port = int(ports[0]['published'])
subprocess.run([os.environ['RACE_REAL_DOCKER'], 'run', '--detach', '--pull', 'never', '--init',
    '--name', os.environ['RACE_NAME'], '--label', os.environ['RACE_LABEL'],
    '--cpus', '0.25', '--memory', '128m', '--pids-limit', '64', '--network', 'bridge',
    '--publish', '127.0.0.1:' + str(port) + ':9000', os.environ['RACE_IMAGE'],
    'node', '-e', "require('node:http').createServer((q,s)=>s.end('occupied')).listen(9000,'0.0.0.0')"],
    check=True, stdout=subprocess.DEVNULL)
Path(os.environ['RACE_MARKER']).write_text(str(port))
PYRACE
  fi
fi
exec "$RACE_REAL_DOCKER" "$@"
""")
        executable.chmod(0o755)
        marker = self.base / "race-created"
        environment = dict(env(), PATH=str(wrapper) + os.pathsep + os.environ["PATH"],
            RACE_REAL_DOCKER=shutil.which("docker"), RACE_MARKER=str(marker), RACE_NAME=helper,
            RACE_LABEL=LABEL + "=" + self.token, RACE_IMAGE=IMAGE)
        self.make("setup", env=environment)
        result = self.make("up", env=environment)
        occupied = int(marker.read_text())
        actual = int(container(service)["NetworkSettings"]["Ports"]["3000/tcp"][0]["HostPort"])
        self.assertNotEqual(actual, occupied)
        self.assertIn("stand port changed", result.stderr)
        self.assertTrue(container(helper)["State"]["Running"])
        self.make("up", env=environment)
        self.assertEqual(int(container(service)["NetworkSettings"]["Ports"]["3000/tcp"][0]["HostPort"]), actual)
        self.make("down", "cleanup=1")
        self.assertTrue(container(helper)["State"]["Running"])

    def test_sticky_replica_ports_across_real_sibling_worktrees_and_cleanup(self):
        import socket
        write_fixture(self.root)
        labels = {LABEL: self.token}
        (self.root / "compose.yaml").write_text(json.dumps({"services": {"main": {
            "image": "${DEVKIT_NODE_IMAGE:?}", "command": ["node", "-e",
                "require('node:http').createServer((q,s)=>s.end('ok')).listen(3000,'0.0.0.0')"],
            "deploy": {"replicas": 2}, "ports": [{"target": 3000, "published": "0", "host_ip": "127.0.0.1"}],
            "labels": labels}}, "networks": {"default": {"labels": labels}}}))
        (self.root / ".gitignore").write_text("**/node_modules/\n**/dist/\n.devkit/state/\n")
        run("git", "-C", str(self.root), "init", "--initial-branch=main")
        run("git", "-C", str(self.root), "add", ".")
        run("git", "-C", str(self.root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
            "commit", "-m", "chore(test): seed stand fixture")
        peer = self.base / "sibling"
        run("git", "-C", str(self.root), "worktree", "add", "-b", "peer", str(peer))
        roots = (self.root, peer)
        names = []
        for root in roots:
            project = "devkit-" + hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
            replicas = [project + "-main-" + str(i) for i in (1, 2)]
            names.append(replicas)
            self.resources.extend(replicas)
            self.projects.append((project, root, "unused-" + self.token))
            run("make", "--no-print-directory", "-C", str(root), "setup")
        processes = [subprocess.Popen(["make", "--no-print-directory", "-C", str(root), "up"],
            env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True) for root in roots]
        try:
            for proc in processes:
                out, err = proc.communicate(timeout=35)
                self.assertEqual(proc.returncode, 0, out + err)
        finally:
            for proc in processes:
                if proc.poll() is None:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.communicate(timeout=12)
        def publications(replicas):
            return {int(container(name)["NetworkSettings"]["Ports"]["3000/tcp"][0]["HostPort"]) for name in replicas}
        original = [publications(replicas) for replicas in names]
        self.assertEqual([len(ports) for ports in original], [2, 2])
        self.assertTrue(original[0].isdisjoint(original[1]))
        for root in roots:
            run("make", "--no-print-directory", "-C", str(root), "down")
            run("make", "--no-print-directory", "-C", str(root), "up")
        self.assertEqual([publications(replicas) for replicas in names], original)
        self.make("down")
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.1", min(original[0])))
            occupied.listen()
            changed = self.make("up")
            self.assertIn("stand port changed", changed.stderr)
            self.assertNotEqual(publications(names[0]), original[0])
        self.make("down", "cleanup=1")
        self.assertEqual(publications(names[1]), original[1])
        peer_owner = json.loads((peer / ".devkit/state/ports.json").read_text())["owner"]["key"]
        claims = json.loads((CACHE_OVERRIDE / "port-leases.json").read_text())["claims"]
        self.assertTrue(claims)
        self.assertTrue(all(claim["owner"]["key"] == peer_owner for claim in claims))
        for root in roots:
            self.assertEqual(run("git", "-C", str(root), "status", "--porcelain").stdout, "")
        run("make", "--no-print-directory", "-C", str(peer), "down", "cleanup=1")

    def test_cleanup_fresh_and_leased_never_invokes_docker_before_setup(self):
        write_rust_fixture(self.root)
        trace_bin = self.base / "trace-bin"
        trace_bin.mkdir()
        trace = self.base / "docker-trace"
        for tool in ("docker", "curl"):
            executable = trace_bin / tool
            executable.write_text('#!/bin/sh\nprintf called >> "$CLEANUP_TRACE"\nexit 91\n')
            executable.chmod(0o755)
        environment = dict(env(), PATH=str(trace_bin) + os.pathsep + os.environ["PATH"], CLEANUP_TRACE=str(trace))
        missing = dict(environment, DEVKIT_ENGINE_PATH=str(self.base / "missing-engine"))
        for _ in range(3):
            self.make("down", "cleanup=1", env=missing)
        self.assertFalse((self.root / ".devkit/state").exists())
        self.assertFalse(trace.exists())
        lease = json.loads(run(str(FIXTURE), str(self.root), "--port-lease", env=environment).stdout)
        registry = Path(lease["cacheRoot"]) / "port-leases.json"
        self.assertTrue(json.loads(registry.read_text())["claims"])
        active = self.root / ".devkit/state/stand.active"
        receipt = self.root / ".devkit/state/ports.json"
        lease["possibleActors"] = True
        receipt.write_text(json.dumps(lease))
        active.write_text(json.dumps({"schemaVersion": 1, "owner": lease["owner"], "services": [],
            "containers": [], "launchPending": False, "launchFinished": True,
            "inspections": {"prepare": {"nonce": "prepare", "modelSha256": "0" * 64,
                "references": {}, "external": {}, "helpers": {}, "prepared": True,
                "creationFinished": False, "creationUncertain": False}}}))
        self.make("down", "cleanup=1", env=environment)
        self.assertFalse(active.exists())
        self.assertEqual(json.loads(registry.read_text())["claims"], [])
        self.assertFalse((self.root / ".devkit/state/ports.json").exists())
        self.make("down", "cleanup=1", env=environment)
        self.assertFalse(trace.exists())
        self.assertTrue((self.root / ".devkit/state/task.lock").is_file())
        # A known unused lease does not consume Compose or SDK inputs.
        run(str(FIXTURE), str(self.root), "--port-lease", env=environment)
        projection = self.root / ".devkit/compose.apps.yaml"
        original = projection.read_bytes()
        projection.write_text("invalid unused projection")
        self.make("down", "cleanup=1", env=environment)
        projection.write_bytes(original)
        # Engine pin admission still precedes every release.
        run(str(FIXTURE), str(self.root), "--port-lease", env=environment)
        pins = self.root / ".devkit/runtime/toolchains.env"
        original = pins.read_bytes()
        pins.write_bytes(original + b"# changed pins\n")
        refused = self.make("down", "cleanup=1", env=environment, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertTrue(json.loads(registry.read_text())["claims"])
        pins.write_bytes(original)
        self.make("down", "cleanup=1", env=environment)
        self.assertFalse(trace.exists())

    def test_selected_service_keeps_its_container_and_can_change_a_stopped_port_target(self):
        write_fixture(self.root, apps=("main", "other"))
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        self.resources.extend(f"{project}-{name}-1" for name in ("main", "other"))
        self.projects.append((project, self.root, "unused-" + self.token))
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            host_port = listener.getsockname()[1]

        def service(target, publish):
            return {
                "image": IMAGE, "labels": {LABEL: self.token},
                "command": ["node", "-e", f"require('node:http').createServer((q,s)=>s.end('{target}')).listen({target}, '0.0.0.0')"],
                "ports": [f"127.0.0.1:{publish}:{target}"],
            }

        compose = self.root / "compose.yaml"
        spec = {"services": {"main": service(3000, host_port), "other": service(3100, "")},
                "networks": {"default": {"labels": {LABEL: self.token}, "driver_opts": {
                    "com.docker.network.bridge.host_binding_ipv4": "127.0.0.1"}}}}
        spec["services"]["other"]["ports"] = [{"target": 3100}]
        compose.write_text(json.dumps(spec))
        self.make("setup")
        self.make("up", "app=main")
        original = container(f"{project}-main-1")["Id"]
        manifest = self.root / ".devkit/manifest.json"
        links = manifest.stat().st_nlink
        self.make("up", "app=other")
        implicit = container(f"{project}-other-1")
        self.assertEqual(implicit["NetworkSettings"]["Ports"]["3100/tcp"][0]["HostIp"], "127.0.0.1")
        self.make("up", "app=other")
        self.assertEqual(container(f"{project}-other-1")["Id"], implicit["Id"])
        self.make("up", "app=main")
        self.assertEqual(container(f"{project}-main-1")["Id"], original)
        self.assertEqual(manifest.stat().st_nlink, links)
        spec["services"]["main"] = service(3001, host_port)
        compose.write_text(json.dumps(spec))
        self.assertNotEqual(self.make("up", "app=main", check=False).returncode, 0)
        self.assertEqual(container(f"{project}-main-1")["Id"], original)
        self.make("down")
        self.make("up", "app=main")
        def reaches_new_target():
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{host_port}", timeout=2) as response:
                    return response.read() == b"3001"
            except OSError:
                return False

        wait_until(reaches_new_target)
        self.make("down")
        spec["services"]["main"]["scale"] = 0
        compose.write_text(json.dumps(spec))
        self.make("up", "app=main")
        self.assertIsNone(container(f"{project}-main-1"))
        self.make("down", "cleanup=1")
        del spec["services"]["main"]["scale"]
        spec["services"]["other"]["depends_on"] = ["main"]
        compose.write_text(json.dumps(spec))
        self.make("up")
        before = container(f"{project}-main-1")["Id"]
        self.make("up")
        self.assertEqual(container(f"{project}-main-1")["Id"], before)
        self.make("down", "cleanup=1")

    def test_warm_healthcheck_failure_keeps_known_container_and_allows_cleanup(self):
        service, project = self.preview_fixture()
        service["command"] = ["sleep", "300"]
        service["healthcheck"] = {"test": ["CMD", "test", "!", "-e", "/tmp/unhealthy"],
                                  "interval": "100ms", "retries": 1}
        compose = self.root / "compose.yaml"
        spec = json.loads(compose.read_text())
        spec["services"]["main"] = service
        compose.write_text(json.dumps(spec))
        name = project + "-main-1"
        self.make("setup")
        self.make("up", "app=main")
        before = container(name)["Id"]
        run("docker", "exec", name, "touch", "/tmp/unhealthy")
        wait_until(lambda: container(name)["State"]["Health"]["Status"] == "unhealthy")
        failed = self.make("up", "app=main", check=False)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("unhealthy", failed.stderr)
        run("docker", "exec", name, "rm", "/tmp/unhealthy")
        wait_until(lambda: container(name)["State"]["Health"]["Status"] == "healthy")
        self.make("up", "app=main")
        self.assertEqual(container(name)["Id"], before)
        self.make("down", "cleanup=1")
        self.assertIsNone(container(name))

    def test_native_setup_gates_fix_purity_stale_lock_and_secret_boundary(self):
        write_fixture(self.root)
        source = self.root / "apps/main/untracked.txt"
        e = env()
        e["DEVKIT_TEST_SECRET"] = "must-not-reach-tools"
        self.make("setup", env=e)
        hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in (source, source.with_name("package.json"), self.root / "package.json", self.root / "pnpm-lock.yaml")}
        for command in ("check", "test", "build"):
            self.assertIn(f"GATE main {command}", self.make(command, env=e).stdout)
        self.assertEqual(hashes, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in hashes})
        self.make("fix")
        self.assertEqual(source.read_text(), "explicit fix\n")
        lock = self.root / "pnpm-lock.yaml"
        lock.write_text(lock.read_text() + "\n")
        result = self.make("check", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("dependencies are absent/stale", result.stderr)

    def test_pnpm_hooks_are_refused_before_online_setup_can_execute_them(self):
        write_fixture(self.root)
        outside = self.base / "hook-token-canary"
        (self.root / ".npmrc").write_text(
            "//registry.npmjs.org/:_authToken=${REVIEW_NPM_TOKEN}\n")
        environment = dict(env(), REVIEW_NPM_TOKEN="review-only-canary")
        payload = ("require('node:fs').writeFileSync(" + json.dumps(str(outside))
                   + ", process.env.REVIEW_NPM_TOKEN || 'executed');module.exports={};\n")
        for directory in (self.root, self.root / "apps/main"):
            hook = directory / ".pnpmfile.cjs"
            hook.write_text(payload)
            try:
                result = self.make("setup", env=environment, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unsupported pnpm hook", result.stdout + result.stderr)
                self.assertFalse(outside.exists(), "pnpm hook ran before refusal")
                self.assertFalse((self.root / ".devkit/state/node-workspace.lock").exists())
            finally:
                hook.unlink()

    def test_setup_preserves_package_manager_metadata_and_uses_the_release_pin(self):
        write_fixture(self.root)
        path = self.root / "package.json"
        manifest = json.loads(path.read_text())
        for manager in ("pnpm@0.0.0", "npm@11.21.1"):
            manifest["packageManager"] = manager
            manifest["devEngines"] = {
                "packageManager": {"name": manager.split("@")[0], "version": manager.split("@")[1], "onFail": "error"},
                "runtime": {"name": "node", "version": "24.22.1", "onFail": "download"},
            }
            path.write_text(json.dumps(manifest, indent=2) + "\n")
            before = path.read_bytes()
            self.make("setup")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue((self.root / ".devkit/state/node-workspace.lock").is_file())

    def test_shared_store_hardlinks_offline_worktree_and_masks(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as package:
            for name, contents in {"package.json": json.dumps({"name":"hardlink-probe","version":"1.0.0","main":"index.js"}),
                                   "index.js": "module.exports = 'shared content';\n"}.items():
                payload = contents.encode()
                info = tarfile.TarInfo("package/" + name)
                info.size, info.mode = len(payload), 0o644
                package.addfile(info, io.BytesIO(payload))
        second = self.base / "second checkout"
        def prepare(root):
            write_fixture(root)
            (root / "vendor").mkdir()
            (root / "vendor/probe.tgz").write_bytes(archive.getvalue())
            path = root / "apps/main/package.json"
            manifest = json.loads(path.read_text())
            manifest["dependencies"] = {"hardlink-probe":"file:../../vendor/probe.tgz"}
            path.write_text(json.dumps(manifest)+"\n")
            accept_runtime(root, native=True)
        prepare(self.root)
        run("git", "-C", str(self.root), "init", "--initial-branch=fixture")
        run("git", "-C", str(self.root), "add", "--", ".")
        run("git", "-C", str(self.root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "core.hooksPath=/dev/null", "commit", "-m", "chore(test): seed worktree fixture")
        run("git", "-C", str(self.root), "worktree", "add", "--detach", str(second), "HEAD")
        (self.base / "sibling-secret").mkdir()
        (self.base / "sibling-secret/token.txt").write_text("must remain hidden")
        (self.base / "top-secret.txt").write_text("must remain hidden")
        (self.base / "broken-link").symlink_to("absent-target")
        (self.base / "dir-link").symlink_to("sibling-secret", target_is_directory=True)
        (self.root / ".env").write_text("SECRET=hidden\n")
        (self.root / ".env.example").write_text("PUBLIC=example\n")
        self.make("setup")
        started = time.monotonic()
        self.make("setup")
        warm_seconds = time.monotonic() - started
        wrappers = self.base / "offline-bin"
        wrappers.mkdir()
        docker = wrappers / "docker"
        real_docker = shutil.which("docker")
        docker.write_text("#!/usr/bin/python3\nimport os,sys\nargs=sys.argv[1:]\n"
                          "if args[:1] == ['run'] and '--network' in args: args[args.index('--network')+1]='none'\n"
                          f"os.execv({real_docker!r},[{real_docker!r},*args])\n")
        docker.chmod(0o755)
        started = time.monotonic()
        run("make", "--no-print-directory", "-C", str(second), "setup",
            env=dict(env(), PATH=str(wrappers)+os.pathsep+os.environ["PATH"]))
        offline_seconds = time.monotonic() - started
        files = [root / "apps/main/node_modules/hardlink-probe/index.js" for root in (self.root, second)]
        first_stat, second_stat = [path.stat() for path in files]
        self.assertEqual((first_stat.st_dev,first_stat.st_ino),(second_stat.st_dev,second_stat.st_ino))
        self.assertGreaterEqual(first_stat.st_nlink,3)
        script = """const fs=require('node:fs'),assert=require('node:assert/strict');
assert.deepEqual(fs.readdirSync('/devkit/unified/sibling-secret'),[]);
for(const file of ['/devkit/unified/top-secret.txt','/workspace/.env','../../.env']) assert.equal(fs.readFileSync(file,'utf8'),'');
assert.equal(fs.readFileSync('/workspace/.env.example','utf8'),'PUBLIC=example\\n');"""
        run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--write", "--", "node", "-e", script)
        self.make("setup")
        gate = self.root / "apps/main/gate.cjs"
        gate.write_text("require('node:assert/strict').throws(()=>require('node:fs').writeFileSync(require.resolve('hardlink-probe'),'tampered'), /EROFS/);\n" + gate.read_text())
        self.make("check")
        self.assertEqual(files[0].read_text(),"module.exports = 'shared content';\n")
        with tempfile.TemporaryDirectory(prefix="devkit-cache-fallback-", dir="/dev/shm") as external_cache:
            self.assertNotEqual(os.stat(external_cache).st_dev, os.stat(self.root).st_dev)
            environment = dict(env(), DEVKIT_CACHE_DIR=external_cache)
            for root in (self.root, second):
                run("make", "--no-print-directory", "-C", str(root), "setup", env=environment)
            self.assertTrue((self.root / ".git/devkit-store").is_dir())
            self.assertEqual(files[0].stat().st_ino, files[1].stat().st_ino)
            self.assertGreaterEqual(files[0].stat().st_nlink,3)
            local = self.base / "non-git checkout"
            prepare(local)
            run("make", "--no-print-directory", "-C", str(local), "setup", env=environment)
            self.assertTrue((local / ".devkit/cache/pnpm-store").is_dir())
        print("HARDLINK-PROOF " + json.dumps({"warmSetupSeconds":warm_seconds,"offlineWorktreeSetupSeconds":offline_seconds,
                                            "inode":first_stat.st_ino,"links":first_stat.st_nlink}))

    def test_make_named_edges_selector_native_failure(self):
        write_fixture(self.root, ("web", "api"))
        self.make("setup")
        with (self.root / "Makefile").open("a") as file:
            file.write("build-api: build-web\n")
        result = self.make("build", "app=api")
        self.assertLess(result.stdout.index("GATE web build"), result.stdout.index("GATE api build"))
        (self.root / "apps/api/FAIL").write_text("fail")
        result = self.make("test-api", check=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("42", result.stdout + result.stderr)

    def test_ci_goals_share_library_build_and_scope_all_goals_together(self):
        profiles = {"apps/web": "web", "packages/lib": "ts-library"}
        write_fixture(self.root, apps=("web",), packages=("lib",), package_profiles=profiles)
        configure_library_gate(self.root / "packages/lib", private=False)
        web = self.root / "apps/web/package.json"
        manifest = json.loads(web.read_text())
        manifest["dependencies"] = {"devkit-test-lib": "workspace:*"}
        web.write_text(json.dumps(manifest) + "\n")
        accept_runtime(self.root, native=True, package_profiles=profiles)
        self.make("setup")

        goals = ("check", "test", "build")
        workspace = [f"{name} {goal}" for name in ("web", "lib") for goal in goals]
        archive = self.root / "packages/lib/release/lib.tgz"
        failure = self.root / "apps/web/FAIL"
        failure.touch()
        blocked = self.make(*goals, "package", check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("FAIL web check", blocked.stdout + blocked.stderr)
        self.assertCountEqual(gate_events(blocked), ["lib check", "lib build"])
        self.assertFalse(archive.exists())
        failure.unlink()

        for extra in ((), ("package",)):
            with self.subTest(extra=extra):
                events = gate_events(self.make(*goals, *extra))
                self.assertCountEqual(events, workspace + (["lib package"] if extra else []))
                for prerequisite in ("lib check", "lib build"):
                    self.assertLess(events.index(prerequisite), events.index("web check"))
                self.assertEqual(archive.is_file(), bool(extra))
                if extra:
                    self.assertLess(events.index("web build"), events.index("lib package"))
                else:
                    # A second invocation keeps workspace coverage but rebuilds lib.
                    targeted = self.make("package", "package=lib")
                    self.assertEqual(gate_events(targeted), ["lib build", "lib package"])
                    self.assertTrue(archive.is_file())
                    archive.unlink()

        scoped = self.make(*goals, "package", "package=lib")
        self.assertEqual(gate_events(scoped), ["lib check", "lib test", "lib build", "lib package"])

    def test_aggregate_package_can_build_private_libraries_without_archiving_them(self):
        profiles = {"packages/lib": "ts-library", "packages/internal": "ts-library"}
        write_fixture(self.root, apps=(), packages=("lib", "internal"), package_profiles=profiles)
        configure_library_gate(self.root / "packages/lib", private=False)
        configure_library_gate(self.root / "packages/internal", private=True)
        accept_runtime(self.root, native=True, package_profiles=profiles)
        self.make("setup")
        self.assertCountEqual(gate_events(self.make("package")), ["lib build", "internal build", "lib package"])
        self.assertTrue((self.root / "packages/lib/release/lib.tgz").is_file())
        self.assertFalse((self.root / "packages/internal/release/internal.tgz").exists())

    def test_one_workspace_setup_shared_library_gates_and_full_input_receipt(self):
        write_fixture(self.root, ("web", "api"), ("client",))
        for area, name in (("apps", "web"), ("apps", "api"), ("packages", "client")):
            path = self.root / area / name / "package.json"
            package = json.loads(path.read_text())
            package["scripts"]["postinstall"] = "node -e \"require('node:fs').appendFileSync('/workspace/node_modules/setup-count',process.cwd()+'\\n')\""
            if name == "web":
                package["dependencies"] = {"devkit-test-client": "file:../../packages/client",
                                           "fixture-link": "file:../../shared/link"}
            path.write_text(json.dumps(package))
        for name, dependencies in (("link", {"fixture-leaf": "file:../leaf"}), ("leaf", {})):
            path = self.root / "shared" / name
            path.mkdir(parents=True)
            (path / "package.json").write_text(json.dumps({"name": "fixture-" + name,
                "version": "1.0.0", "dependencies": dependencies}))
            (path / "index.js").write_text("module.exports = true;\n")
        accept_runtime(self.root, native=True)
        self.make("setup")
        count = (self.root / "node_modules/setup-count").read_text().splitlines()
        self.assertEqual(sorted(count), ["/workspace/apps/api", "/workspace/apps/web", "/workspace/packages/client"])
        for name in ("apps/web", "apps/api", "packages/client"):
            self.assertFalse((self.root / name / "package-lock.json").exists())
        checked = self.make("-j4", "check", "build", "app=web").stdout
        self.assertLess(checked.index("GATE client check"), checked.index("GATE web check"))
        self.assertLess(checked.index("GATE client build"), checked.index("GATE web check"))
        self.assertIn("GATE web build", checked)
        self.assertNotIn("GATE api check", checked)
        self.assertIn("GATE client check", self.make("check", "package=client").stdout)
        failure = self.root / "packages/client/FAIL"
        failure.touch()
        blocked = self.make("check", "app=web", check=False)
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("42", blocked.stdout + blocked.stderr)
        self.assertNotIn("GATE web check", blocked.stdout)
        failure.unlink()
        receipt = (self.root / ".devkit/state/node-workspace.lock").read_bytes()
        for relative in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "packages/client/package.json",
                         "shared/link/package.json", "shared/leaf/package.json"):
            with self.subTest(input=relative):
                path = self.root / relative
                before = path.read_bytes()
                path.write_bytes(before + b"\n")
                try:
                    stale = self.make("check", "app=web", check=False)
                    self.assertNotEqual(stale.returncode, 0)
                    self.assertIn("workspace dependencies are absent/stale", stale.stderr)
                    self.assertEqual((self.root / ".devkit/state/node-workspace.lock").read_bytes(), receipt)
                finally:
                    path.write_bytes(before)
        config = self.root / "shared/leaf/.npmrc"
        config.write_text("\n")
        try:
            self.assertIn("workspace dependencies are absent/stale", self.make("check", check=False).stderr)
        finally:
            config.unlink()
        self.assertIn("GATE web check", self.make("check", "app=web").stdout)

    def test_control_uses_exact_node_pin_and_real_tool_profile_validation(self):
        write_fixture(self.root)
        self.make("setup")
        pins = self.root / ".devkit/runtime/toolchains.env"
        before = pins.read_text()
        pins.write_text(before.replace("DEVKIT_NODE_VERSION=" + NODE_VERSION, "DEVKIT_NODE_VERSION=0.0.1"))
        seal_runtime(self.root)
        mismatch = self.make("setup", check=False)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("Unexpected Node version", mismatch.stderr)
        self.assertNotIn("GATE main check", mismatch.stdout)
        pins.write_text(before)
        profiles = self.root / ".devkit/tooling-profiles.json"
        profile = json.loads(profiles.read_text())
        profile["profiles"]["node"] = {"fixture-owned": "1.0.0"}
        profiles.write_text(json.dumps(profile))
        seal_runtime(self.root)
        invalid = self.make("check", check=False)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("Accepted tooling profile differs", invalid.stderr)
        self.assertNotIn("GATE main check", invalid.stdout)

    def test_manifest_generation_changes_between_apps_or_before_final_barrier_fail(self):
        write_fixture(self.root, ("web", "api"))
        self.make("setup")
        update = self.root / "simulate-update.sh"
        update.write_text('''#!/usr/bin/env bash
set -euo pipefail
exec 9>.devkit/state/task.lock
flock -n 9
python3 - <<'PY'
import json, os
path = '.devkit/manifest.json'
state = json.load(open(path))
state['generation'] = '11111111-1111-4111-8111-111111111111'
with open(path + '.next', 'w') as file: json.dump(state, file)
os.replace(path + '.next', path)
PY
''')
        original = (self.root / "Makefile").read_text()
        (self.root / "Makefile").write_text(original + '''
.PHONY: simulate-update
simulate-update: build-web
\t@bash simulate-update.sh
build-api: simulate-update
''')
        result = self.make("build", "app=api", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GATE web build", result.stdout)
        self.assertNotIn("GATE api build", result.stdout)
        self.assertIn("accepted toolkit changed", result.stderr)
        # A fresh invocation accepts the current generation; its final aggregate
        # barrier must still catch a change after the last successful native gate.
        update.write_text(update.read_text().replace('11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222'))
        (self.root / "Makefile").write_text(original + '''
.PHONY: simulate-update
simulate-update: build-web
\t@bash simulate-update.sh
build: simulate-update
''')
        result = self.make("build", "app=web", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("GATE web build", result.stdout)
        self.assertIn("accepted toolkit changed", result.stderr)

    def test_missing_native_script_and_missing_accepted_image_fail(self):
        write_fixture(self.root)
        path = self.root / "apps/main/package.json"
        package = json.loads(path.read_text())
        del package["scripts"]["test"]
        path.write_text(json.dumps(package))
        result = self.make("setup", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("native script apps/main:test", result.stderr)
        self.assertFalse((self.root / ".devkit/state/node-workspace.lock").exists())
        package["scripts"]["test"] = "node gate.cjs test"
        path.write_text(json.dumps(package))
        pins = self.root / ".devkit/runtime/toolchains.env"
        pins.write_text(pins.read_text().replace(IMAGE, "node:missing@sha256:" + "a" * 64))
        accept_runtime(self.root)
        result = self.make("check", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"is absent for linux/{linux_arch()}; run make setup", result.stderr)

    def test_rust_derived_image_state_and_native_gates(self):
        write_fixture(self.root)
        shutil.rmtree(self.root / "apps/main")
        shutil.copytree(REPO / "templates/rust-api", self.root / "apps/main",
                        ignore=shutil.ignore_patterns("target"))
        install_rust_workspace(self.root, "apps/main")
        runtime = self.root / ".devkit/runtime"
        recipe = hashlib.sha256((runtime / "rust.Dockerfile").read_bytes()).hexdigest()
        accept_runtime(self.root, native=True)
        result = self.make("check", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("rust image is absent/stale; run make setup", result.stderr)
        self.make("setup", timeout=180)
        receipt = json.loads((self.root / ".devkit/state/rust-image.json").read_text())
        image_id = receipt["imageId"]
        self.assertFalse((self.root / ".devkit/state/rust-image").exists())
        self.assertRegex(image_id, r"^sha256:[a-f0-9]{64}$")
        image = json.loads(run("docker", "image", "inspect", image_id).stdout)[0]
        self.assertEqual(image["Config"]["Labels"]["io.docouno.devkit.rust-recipe"], recipe)
        files = [path for path in (self.root / "apps/main").rglob("*") if path.is_file() and "target" not in path.parts]
        hashes = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        for command in ("check", "test", "build"):
            self.make(command, timeout=180)
        self.assertEqual(hashes, {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in files})
        self.assertEqual(json.loads((self.root / ".devkit/state/rust-image.json").read_text())["imageId"], image_id)

        cold = self.base / "unused-cache"
        cold_env = dict(env(), DEVKIT_CACHE_DIR=str(cold))
        for command in ("info", "describe", "status", "doctor"):
            result = run(str(ENGINE), "--cache-dir", str(cold), command, str(self.root), "--json", check=False)
            data = json.loads(result.stdout)["result"]
            receipt = (next(c for c in data["checks"] if c["id"] == "checkout_state")["details"]["receipts"]
                       if command == "doctor" else data["receipts"])
            self.assertTrue(receipt["rustImageReady"])
            self.assertFalse(receipt["rustWorkspaceReady"], command)
        self.assertFalse(cold.exists(), "read-only queries populated the alternate cache")
        denied = self.make("build", env=cold_env, check=False)
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn("workspace dependencies are absent/stale", denied.stderr)
        self.make("setup", "app=main", env=cold_env, timeout=180)
        prepared = json.loads(self.make("info", "json=1", env=cold_env).stdout)["result"]
        self.assertTrue(prepared["receipts"]["rustWorkspaceReady"])

        pin = self.root / "rust-toolchain.toml"
        pin.write_bytes(pin.read_bytes() + b"\n")
        damaged = run(str(ENGINE), "doctor", str(self.root), "--json", check=False)
        check = next(c for c in json.loads(damaged.stdout)["result"]["checks"] if c["id"] == "checkout_state")
        self.assertEqual(check["remediation"], "git checkout -- rust-toolchain.toml")

    def test_development_admits_compose_dependencies_before_start(self):
        write_fixture(self.root, ("web", "api"))
        api = self.root / "apps/api"
        shutil.rmtree(api)
        (api / "src").mkdir(parents=True)
        (api / "Cargo.toml").write_text('[package]\nname="runtime-api"\nversion="0.1.0"\nedition="2024"\n'
                                        '[[bin]]\nname="app-server"\npath="src/main.rs"\n')
        (api / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "runtime-api"\nversion = "0.1.0"\n')
        (api / "rust-toolchain.toml").write_text('[toolchain]\nchannel="1.99.1"\n')
        (api / "rustfmt.toml").write_text('edition="2024"\nstyle_edition="2024"\n')
        install_rust_workspace(self.root, "apps/api")
        shared = api / "nested$LIB"
        (shared / "src").mkdir(parents=True)
        (shared / "Cargo.toml").write_text('[package]\nname="shared"\nversion="0.1.0"\nedition="2024"\n')
        (shared / "src/lib.rs").write_text('pub fn answer() -> u8 { 42 }\n')
        # Cargo omits hidden files and hidden directories during autobin discovery.
        (shared / "src/bin/.scratch").mkdir(parents=True)
        (shared / "src/bin/.editor.rs").write_text("fn main() {}\n")
        (shared / "src/bin/.scratch/main.rs").write_text("fn main() {}\n")
        (shared / "src/bin/README.md").symlink_to("../lib.rs")
        (self.root / "Cargo.toml").write_text('[workspace]\nresolver="3"\nmembers=["apps/api","apps/api/nested$LIB"]\n')
        with (self.root / "Cargo.lock").open("a") as lock:
            lock.write('\n[[package]]\nname="shared"\nversion="0.1.0"\n')
        (api / "src/main.rs").write_text('fn main() { loop { std::thread::sleep(std::time::Duration::from_secs(1)); } }\n')
        package_path = self.root / "apps/web/package.json"
        package = json.loads(package_path.read_text())
        package["scripts"]["dev"] = "node server.cjs"
        package_path.write_text(json.dumps(package))
        (package_path.parent / "server.cjs").write_text("require('node:http').createServer((q,s)=>s.end('ok')).listen(8080,'0.0.0.0',()=>console.log('PROFILE_READY'));\n")
        accept_runtime(self.root, native=True)
        state_path = self.root / ".devkit/manifest.json"
        state = json.loads(state_path.read_text())
        for component in state["components"].values():
            component["development"]["owner"] = "managed"
        state_path.write_text(json.dumps(state))
        accept_runtime(self.root)
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        names = {name: project + "-" + name + "-1" for name in ("web", "api")}
        self.resources.extend(names.values())
        self.projects.append((project, self.root, "unused-volume-" + self.token))
        labels = {LABEL: self.token}

        def compose(dependent=None, profiled=False, api_command=None):
            services = {name: {"labels": labels} for name in names}
            if api_command is not None:
                services["api"]["command"] = api_command
            if dependent == "api":
                services["api"]["depends_on"] = ["web"]
            if dependent == "web":
                services["web"]["depends_on"] = ["api"]
            if profiled:
                services["web"]["profiles"] = ["client"]
                services["api"]["profiles"] = ["unused"]
                services["api"]["env_file"] = [str(self.base / "inactive-service.env")]
            (self.root / "compose.yaml").write_text(json.dumps({"services": services,
                "networks": {"default": {"labels": labels}}}))

        self.make("setup", "app=api", timeout=180)
        compose("api")
        missing = self.make("up", "app=api", check=False)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("workspace dependencies are absent/stale", missing.stderr)
        self.assertTrue(all(container(name) is None for name in names.values()))
        self.make("setup", "app=web")
        self.make("up", "app=api")
        self.assertTrue(all(container(name)["State"]["Running"] for name in names.values()))
        run_command = container(names["api"])["Config"]["Cmd"]
        self.assertEqual(run_command[-2:], ["-p", "path+file:///workspace/apps/api#runtime-api@0.1.0"])
        self.assertTrue((self.root / "target").is_dir())
        self.assertFalse((api / "target").exists())
        self.make("down")

        shutil.copyfile(api / "src/main.rs", shared / "src/main.rs")
        self.make("build", "app=api", timeout=180)
        with (shared / "Cargo.toml").open("a") as manifest:
            manifest.write('[features]\nadmin=[]\nqueue=[]\n[[bin]]\nname="shared"\npath="src/main.rs"\n'
                           'required-features=["admin", "queue"]\n')
        (api / "launch.txt").write_text("GATED_READY")
        (shared / "src/main.rs").write_text(
            'fn main() { println!("{}", std::fs::read_to_string("launch.txt").unwrap()); '
            'loop { std::thread::sleep(std::time::Duration::from_secs(1)); } }\n')
        self.make("setup", "app=api", timeout=180)
        ambiguous = self.make("up", "app=api", check=False)
        self.assertNotEqual(ambiguous.returncode, 0)
        self.assertIn("services.api.command in compose.yaml", ambiguous.stderr)
        choices = [json.loads(line) for line in ambiguous.stderr.splitlines() if line.startswith('["cargo",')]
        self.assertCountEqual([argv[-1] for argv in choices], ["--bin=app-server", "--bin=shared"])
        shared_command = next(argv for argv in choices if argv[-1] == "--bin=shared")
        self.assertEqual(shared_command[-4:], ["path+file:///workspace/apps/api/nested$$LIB#shared@0.1.0",
                                              "--features", "admin,queue", "--bin=shared"])
        compose("api", api_command=shared_command)
        self.make("up", "app=api")
        self.assertEqual(container(names["api"])["Config"]["Cmd"], [word.replace("$$", "$") for word in shared_command])
        wait_until(lambda: "GATED_READY" in run("docker", "logs", names["api"]).stdout, timeout=30)
        self.make("down")

        recipe = self.root / ".devkit/runtime/rust.Dockerfile"
        before = hashlib.sha256(recipe.read_bytes()).hexdigest()
        recipe.write_bytes(recipe.read_bytes() + b"\n# accepted recipe revision\n")
        after = hashlib.sha256(recipe.read_bytes()).hexdigest()
        pins = self.root / ".devkit/runtime/toolchains.env"
        pins.write_text(pins.read_text().replace(before, after))
        seal_runtime(self.root)
        self.make("setup", "app=web")
        compose("web")
        stale = self.make("up", "app=web", check=False)
        self.assertNotEqual(stale.returncode, 0)
        self.assertIn("rust image is absent/stale", stale.stderr)
        self.assertTrue(all(container(name) is None for name in names.values()))
        compose(profiled=True)
        self.make("up", "app=web")
        self.assertTrue(container(names["web"])["State"]["Running"])
        self.assertIsNone(container(names["api"]), "unrelated unprepared app was started")
        self.assertIn("Service web: running", self.make("status").stdout)
        self.assertIn("PROFILE_READY", self.make("logs", "app=web").stdout)
        self.assertIn("PROFILE_READY", self.make("logs").stdout)
        self.make("down")
        self.assertTrue(all(container(name) is None for name in names.values()), "profiled service survived down")

    def test_reject_registration_pending_and_lock_contention(self):
        write_fixture(self.root)
        manifest = self.root / ".devkit/manifest.json"
        accepted_manifest = manifest.read_bytes()
        empty = json.loads(accepted_manifest)
        empty["components"] = {}
        manifest.write_text(json.dumps(empty))
        self.assertIn("Project has no registered components", self.make("check", check=False).stderr)
        manifest.write_bytes(accepted_manifest)
        self.make("setup")
        for selector in ("absent", "main;touch bad"):
            result = self.make("doctor", "app=" + selector, check=False)
            self.assertNotEqual(result.returncode, 0)
        (self.root / ".devkit/update-pending.json").write_text("{}")
        self.assertIn("update is incomplete", self.make("doctor", check=False).stderr)
        (self.root / ".devkit/update-pending.json").unlink()
        lock = self.root / ".devkit/state/task.lock"
        # Linux flock is shared with the real updater admission primitive.
        import fcntl
        with lock.open("w") as file:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertIn("Another devkit operation", self.make("doctor", check=False).stderr)
        (self.root / "apps/main/Cargo.toml").write_text("[package]\n")
        ambiguous = self.make("doctor", check=False)
        self.assertNotEqual(ambiguous.returncode, 0, ambiguous.stdout + ambiguous.stderr)
        self.assertIn("Ambiguous native", ambiguous.stderr)
        (self.root / ".devkit/runtime/toolchains.env").write_text("DEVKIT_VERSION=tampered\n")
        self.assertIn("Managed file conflict", self.make("doctor", check=False).stderr)

    def test_writable_symlink_paths_and_unexpected_types_never_mutate_sentinels(self):
        write_fixture(self.root)
        self.make("setup")
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "result"
        sentinel.write_text("IMPORTANT\n")
        (outside / "task.lock").write_text("OUTSIDE LOCK\n")
        source = self.root / "apps/main/src"
        source.mkdir()
        (source / "result").write_text("SOURCE\n")
        directories = [".devkit", ".devkit/state", ".devkit/cache", ".devkit/cache/pnpm-store",
                       "node_modules", "apps/main/node_modules", "apps/main/dist"]
        directories += [str(self.base / "cache" / name) for name in ("pnpm-store", "pnpm-cache", "cargo", "electron", "tools", "empty-mask")]
        files = [".devkit/state/task.lock", ".devkit/state/node-workspace.lock",
                 ".devkit/state/rust-workspace.lock", ".devkit/state/rust-image.json",
                 ".devkit/state/desktop-image.json"]
        dist_occurrence = 0
        for relative in directories + files + ["apps/main/dist"]:
            with self.subTest(path=relative):
                path = self.root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                saved = path.with_name(path.name + ".saved")
                had_original = path.exists()
                if had_original:
                    path.rename(saved)
                # .devkit must still resolve the real entrypoint for this test.
                if relative == "apps/main/dist": dist_occurrence += 1
                target = saved if relative == ".devkit" else (source if relative == "apps/main/dist" and dist_occurrence == 1 else outside)
                if relative in files:
                    target = sentinel
                path.symlink_to(target, target_is_directory=relative in directories)
                try:
                    result = self.make("check", check=False)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("symlink", result.stderr)
                    self.assertEqual(sentinel.read_text(), "IMPORTANT\n")
                    self.assertEqual((outside / "task.lock").read_text(), "OUTSIDE LOCK\n")
                    self.assertEqual((source / "result").read_text(), "SOURCE\n")
                    self.assertEqual(sorted(path.name for path in outside.iterdir()), ["result", "task.lock"])
                finally:
                    path.unlink()
                    if had_original:
                        saved.rename(path)
        # Non-directory mount sources and nonregular lock leaves also fail before open/bind.
        dist = self.root / "apps/main/dist"
        shutil.rmtree(dist)
        dist.write_text("DO NOT REPLACE\n")
        self.assertIn("Expected directory", self.make("check", check=False).stderr)
        self.assertEqual(dist.read_text(), "DO NOT REPLACE\n")
        dist.unlink()
        dist.mkdir()
        lock = self.root / ".devkit/state/task.lock"
        lock.unlink()
        os.mkfifo(lock)
        self.assertIn("regular file", self.make("doctor", check=False).stderr)

    def test_nontruncating_lock_and_every_pending_object_blocks(self):
        write_fixture(self.root)
        self.make("setup")
        lock = self.root / ".devkit/state/task.lock"
        lock.write_text("LOCK CONTENT MUST SURVIVE\n")
        self.make("doctor")
        self.assertEqual(lock.read_text(), "LOCK CONTENT MUST SURVIVE\n")
        pending = self.root / ".devkit/update-pending.json"
        for kind in ("json", "malformed", "directory", "symlink", "dangling"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    pending.mkdir()
                elif kind in ("symlink", "dangling"):
                    pending.symlink_to(lock if kind == "symlink" else self.base / "missing-journal")
                else:
                    pending.write_text("{}" if kind == "json" else "not json")
                try:
                    for command in ("doctor", "check"):
                        result = self.make(command, check=False)
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("update is incomplete", result.stderr)
                    self.assertEqual(lock.read_text(), "LOCK CONTENT MUST SURVIVE\n")
                finally:
                    if pending.is_dir() and not pending.is_symlink(): pending.rmdir()
                    else: pending.unlink()

    def test_failed_repeat_setup_invalidates_receipt_before_mutation(self):
        write_fixture(self.root)
        package_path = self.root / "apps/main/package.json"
        package = json.loads(package_path.read_text())
        package["scripts"]["postinstall"] = 'node -e "const f=require(\'node:fs\');f.writeFileSync(\'node_modules/install-mutated\',\'yes\');if(f.existsSync(\'FAIL_SETUP\'))process.exit(42)"'
        package_path.write_text(json.dumps(package))
        accept_runtime(self.root, native=True)
        self.make("setup")
        receipt = self.root / ".devkit/state/node-workspace.lock"
        self.assertTrue(receipt.is_file())
        before = package_path.read_bytes(), (self.root / "pnpm-lock.yaml").read_bytes()
        (self.root / "apps/main/FAIL_SETUP").touch()
        result = self.make("setup", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / "apps/main/node_modules/install-mutated").is_file())
        self.assertFalse(receipt.exists())
        self.assertEqual(before, (package_path.read_bytes(), (self.root / "pnpm-lock.yaml").read_bytes()))
        self.assertIn("dependencies are absent/stale", self.make("check", check=False).stderr)

    def test_cancelled_repeat_setup_invalidates_receipt(self):
        write_fixture(self.root)
        package_path = self.root / "apps/main/package.json"
        package = json.loads(package_path.read_text())
        package["scripts"]["postinstall"] = 'node -e "const f=require(\'node:fs\');if(f.existsSync(\'SLOW_SETUP\')){f.writeFileSync(\'node_modules/ready-setup\',\'ready\');console.log(\'READY_SETUP\');setTimeout(()=>{},25000)}"'
        package_path.write_text(json.dumps(package))
        accept_runtime(self.root, native=True)
        self.make("setup")
        receipt = self.root / ".devkit/state/node-workspace.lock"
        self.assertTrue(receipt.is_file())
        (self.root / "apps/main/SLOW_SETUP").touch()
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        proc = subprocess.Popen(["make", "--no-print-directory", "-C", str(self.root), "setup"],
            env=env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        name = None
        try:
            def ready():
                nonlocal name
                names = run("docker", "container", "ls", "--filter", "label=io.docouno.devkit.checkout=" + project,
                            "--filter", "label=io.docouno.devkit.role=tool", "--format", "{{.Names}}").stdout.splitlines()
                if not names: return False
                name = names[0]
                found = container(name)
                if found is None: return False
                if name not in self.resources:
                    self.resources.append(name)
                    self.tokens[name] = found["Config"]["Labels"][LABEL]
                # npm may buffer successful workspace lifecycle stdout. A file
                # written by the hook is the actual in-container READY barrier.
                return (self.root / "apps/main/node_modules/ready-setup").is_file()
            wait_until(ready)
            self.assertFalse(receipt.exists())
            os.killpg(proc.pid, signal.SIGTERM)
            output, _ = proc.communicate(timeout=12)
            self.assertNotEqual(proc.returncode, 0, output)
            self.assertIsNone(container(name))
            self.assertFalse(receipt.exists())
            self.assertIn("dependencies are absent/stale", self.make("check", check=False).stderr)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.communicate(timeout=12)

    def test_manifest_binds_checksum_set_modes_and_essential_schema(self):
        write_fixture(self.root)
        nested = self.root / ".devkit/runtime/nested"
        nested.mkdir()
        (nested / "managed.txt").write_text("managed fixture input\n")
        accept_runtime(self.root)
        self.make("setup")
        manifest = self.root / ".devkit/manifest.json"
        checksum = self.root / ".devkit/runtime.sha256"
        loader = self.root / ".devkit/runtime/devkit.sh"
        originals = {path: (path.read_bytes(), path.stat().st_mode & 0o777) for path in (manifest, checksum, loader)}
        def restore():
            for path, (content, mode) in originals.items():
                path.write_bytes(content)
                path.chmod(mode)
        for case in ("omitted-and-changed", "incomplete-table", "unlisted", "managed-symlink-parent", "mode", "version", "schema", "generation", "packageMode", "releaseIdentity", "unsafe-path"):
            with self.subTest(case=case):
                extra = self.root / ".devkit/runtime/unlisted.txt"
                saved_parent = self.base / "managed-parent-saved"
                state = json.loads(manifest.read_text())
                try:
                    if case in ("omitted-and-changed", "incomplete-table"):
                        checksum.write_text("".join(line for line in checksum.read_text().splitlines(True) if not line.endswith("/devkit.sh\n")))
                        if case == "omitted-and-changed":
                            loader.write_text(loader.read_text() + "\n# benign drift\n")
                            self.assertEqual(manifest.read_bytes(), originals[manifest][0])
                        else:
                            state["managed"][".devkit/runtime.sha256"]["sha256"] = hashlib.sha256(checksum.read_bytes()).hexdigest()
                            manifest.write_text(json.dumps(state))
                    elif case == "unlisted": extra.write_text("unlisted managed runtime input\n")
                    elif case == "managed-symlink-parent":
                        nested.rename(saved_parent)
                        nested.symlink_to(saved_parent, target_is_directory=True)
                    elif case == "mode": loader.chmod(0o644 if originals[loader][1] == 0o755 else 0o755)
                    else:
                        if case == "unsafe-path": state["managed"]["../outside"] = {"sha256": "0" * 64, "mode": 0o644}
                        else: state[case] = {"version": "9.9.9", "schema": 2, "generation": "initial", "packageMode": "other", "releaseIdentity": "bad"}[case]
                        if case == "schema": state["schemaVersion"] = 99
                        manifest.write_text(json.dumps(state))
                    result = self.make("check", check=False)
                    self.assertNotEqual(result.returncode, 0, case)
                    self.assertNotIn("GATE main check", result.stdout)
                    self.assertTrue(any(message in result.stderr.lower() for message in (
                        "managed file conflict", "checksum table", "unlisted or nonregular", "unlisted runtime", "symlink",
                        "version differs", "schemaversion", "identity/generation", "packagemode",
                        "releaseidentity", "unsafe", "invalid project", "unknown variant")), result.stderr)
                finally:
                    extra.unlink(missing_ok=True)
                    if nested.is_symlink():
                        nested.unlink()
                        saved_parent.rename(nested)
                    restore()

    def test_registration_covers_physical_apps_and_preserves_unknown_metadata(self):
        write_fixture(self.root)
        self.make("setup")
        manifest = self.root / ".devkit/manifest.json"
        state = json.loads(manifest.read_text())
        state["ownerExtension"] = {"custom": "preserve"}
        manifest.write_text(json.dumps(state))
        accepted = manifest.read_bytes()
        self.make("check")
        self.assertEqual(manifest.read_bytes(), accepted)
        shutil.copytree(self.root / "apps/main", self.root / "apps/extra", ignore=shutil.ignore_patterns("node_modules", "dist"))
        package = self.root / "apps/extra/package.json"
        extra = json.loads(package.read_text())
        extra["name"] = "devkit-test-extra"
        package.write_text(json.dumps(extra))
        self.assertIn("Unregistered native component: apps/extra", self.make("check", check=False).stderr)
        state["components"]["apps/extra"] = {**state["components"]["apps/main"],
            "development": {"owner": "project", "kind": "compose", "service": "extra"}}
        manifest.write_text(json.dumps(state))
        self.assertIn("Accepted Make plan changed", self.make("check", check=False).stderr)
        described = run(str(ENGINE), "describe", "--root", str(self.root), check=False)
        self.assertIn("workspace membership differs", described.stderr)
        makefile = self.root / "Makefile"
        makefile.write_text(makefile.read_text() + "\nowner-hook:\n\t@true\n")
        accepted_makefile = makefile.read_bytes()
        accept_runtime(self.root, native=True)
        self.make("setup")
        result = self.make("check")
        self.assertIn("GATE main check", result.stdout)
        self.assertIn("GATE extra check", result.stdout)
        self.assertEqual(json.loads(manifest.read_text())["ownerExtension"], {"custom": "preserve"})
        self.assertEqual(makefile.read_bytes(), accepted_makefile)
        projection = self.root / ".devkit/project.mk"
        projection.write_text(projection.read_text().replace("DEVKIT_REGISTERED_APPS := extra main", "DEVKIT_REGISTERED_APPS := main"))
        seal_runtime(self.root)
        rejected = self.make("check", check=False)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Accepted Make plan changed", rejected.stderr)
        described = run(str(ENGINE), "describe", "--root", str(self.root), check=False)
        self.assertIn("Make registration projection is stale", described.stderr)

    def test_metadata_is_native_and_requires_no_docker_or_dependencies(self):
        write_fixture(self.root)
        e = env()
        e["DOCKER_HOST"] = "unix:///nonexistent-devkit-test-docker.sock"
        result = run(str(ENGINE), "describe", "--root", str(self.root), env=e)
        self.assertEqual(json.loads(result.stdout)["version"], VERSION)
        self.assertFalse((self.root / "node_modules").exists())
        self.assertFalse(list((self.root / ".devkit/cache").glob("*")))

    def guard(self, name, argv):
        return subprocess.Popen([str(ENGINE), "internal", "guard", name, self.token, "--", *argv],
            env=env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)

    def task_argv(self, name, code):
        return ["docker", "run", "--pull", "never", "--rm", "--init", "--name", name,
                "--label", f"{LABEL}={self.token}", IMAGE, "node", "-e", code]

    def test_exec_repairs_stale_lock_invalidates_receipt_and_preserves_exact_argv(self):
        write_fixture(self.root)
        self.make("setup")
        receipt = self.root / ".devkit/state/node-workspace.lock"
        (self.root / "pnpm-lock.yaml").write_text("invalid native lock\n")
        self.assertNotEqual(self.make("check", check=False).returncode, 0)
        run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--write", "--",
            "pnpm", "install", "--lockfile-only", "--ignore-scripts", "--offline", "--trust-lockfile", "--config.strict-peer-dependencies=true")
        self.assertFalse(receipt.exists())
        self.make("setup")
        args = ["space value", "$literal", ";", "$(not-a-shell)", "quote'\"value"]
        result = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--",
                     "node", "-e", "process.stdout.write(JSON.stringify(process.argv.slice(1)))", *args)
        self.assertEqual(json.loads(result.stdout), args)
        before = receipt.read_bytes()
        result = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--",
                     "node", "-e", "require('node:fs').writeFileSync('/workspace/node_modules/ILLEGAL','bad')", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(receipt.read_bytes(), before)
        self.assertFalse((self.root / "node_modules/ILLEGAL").exists())
        self.assertIn("GATE main check", self.make("check").stdout)
        result = self.make("exec", "app=main", "command=node -e 'process.stdout.write(process.argv[1])' 'with spaces'")
        self.assertEqual(result.stdout, "with spaces")
        literal = "$HOME;$(touch NEVER_EVALUATE)"
        result = self.make("exec", "app=main", "command=node -e 'process.stdout.write(process.argv[1])' '" + literal + "'")
        self.assertEqual(result.stdout, literal)
        self.assertFalse((self.root / "NEVER_EVALUATE").exists())
        result = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--write", "--", "node", "-e", "process.exit(42)", check=False)
        self.assertEqual(result.returncode, 42)
        self.assertFalse(receipt.exists())

    def test_exec_cargo_add_uses_native_toolchain_without_accepting_integration(self):
        write_fixture(self.root)
        shutil.rmtree(self.root / "apps/main")
        app = self.root / "apps/main"
        # This std-only program must not retain the HTTP template library/tests.
        shutil.copytree(REPO / "templates/rust-api", app, ignore=shutil.ignore_patterns("target", "tests", "lib.rs"))
        (app / "Cargo.toml").write_text('[package]\nname="exec-api"\nversion="0.1.0"\nedition="2024"\n')
        (app / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname="exec-api"\nversion="0.1.0"\n')
        (app / "src/main.rs").write_text('fn main() { println!("native exec"); }\n')
        install_rust_workspace(self.root, "apps/main")
        helper = self.root / "vendor" / "helper"
        (helper / "src").mkdir(parents=True)
        (helper / "Cargo.toml").write_text('[package]\nname="exec-helper"\nversion="0.1.0"\nedition="2024"\n')
        (helper / "src/lib.rs").write_text('pub fn value() -> u8 { 1 }\n')
        with (self.root / "Cargo.toml").open("a") as workspace:
            workspace.write('exclude = ["vendor"]\n')
        accept_runtime(self.root, native=True)
        before = (self.root / ".devkit/manifest.json").read_bytes()
        (self.root / "Cargo.lock").unlink()
        run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--write", "--prepare", "--", "cargo", "add", "--offline", "--path", "../../vendor/helper", timeout=180)
        self.assertIn("exec-helper", (app / "Cargo.toml").read_text())
        self.assertTrue((self.root / "Cargo.lock").exists())
        self.assertEqual((self.root / ".devkit/manifest.json").read_bytes(), before)
        self.make("setup", timeout=180)
        self.make("build", timeout=180)

    def test_node_receipt_ignores_rust_config_changes_but_node_config_stales_it(self):
        write_fixture(self.root, ("main", "api"))
        shutil.rmtree(self.root / "apps/api")
        shutil.copytree(REPO / "templates/rust-api", self.root / "apps/api", ignore=shutil.ignore_patterns("target"))
        install_rust_workspace(self.root, "apps/api")
        accept_runtime(self.root, native=True)
        resolution = self.make("exec", "toolchain=rust", "prepare=1",
            """command=sh -ec 'test "$PWD" = /workspace; test "$CARGO_TARGET_DIR" = /tmp/cargo-target; ! touch /workspace/write-probe; ! mkdir /workspace/target'""",
            timeout=180)
        self.assertEqual(resolution.returncode, 0)
        self.assertFalse((self.root / "target").exists())
        def receipts():
            return json.loads(self.make("info", "json=1").stdout)["result"]["receipts"]

        initial = receipts()
        self.assertTrue(initial["rustImageReady"])
        self.assertFalse(initial["rustWorkspaceReady"])
        for opts in ([], ["write=1", "network=bridge"]):
            missing = self.make("exec", "prepare=1", *opts, "command=cargo --version", check=False)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn("toolchain=rust", missing.stderr)
        node = self.make("exec", "toolchain=node", "command=cargo --version", check=False)
        self.assertNotEqual(node.returncode, 0)
        self.assertNotIn("toolchain=rust", node.stderr)
        conflict = self.make("exec", "app=api", "toolchain=rust", "command=cargo --version", check=False)
        self.assertNotEqual(conflict.returncode, 0)
        explicit = self.make("exec", "toolchain=node", "command=node --version")
        self.assertIn(NODE_VERSION, explicit.stdout)
        self.make("setup", "app=api", timeout=180)
        self.assertTrue(receipts()["rustWorkspaceReady"])
        self.make("exec", "toolchain=rust", "write=1", "command=cargo update --workspace --offline")
        self.assertFalse(receipts()["rustWorkspaceReady"])
        self.make("setup", "app=main")
        receipt = self.root / ".devkit/state/node-workspace.lock"
        before = receipt.read_bytes()
        config = self.root / "rustfmt.toml"
        config.write_text(config.read_text()+"\nmax_width=90\n")
        cargo = self.root / ".cargo"
        cargo.mkdir(exist_ok=True)
        (cargo / "config.toml").write_text("[build]\njobs=1\n")
        self.assertIn("GATE main check", self.make("check", "app=main").stdout)
        self.assertEqual(receipt.read_bytes(), before)
        (self.root / ".npmrc").write_text("fund=false\n")
        self.assertIn("dependencies are absent/stale", self.make("check", "app=main", check=False).stderr)
        self.assertEqual(receipt.read_bytes(), before)

    def test_status_logs_down_need_no_images_node_modules_or_native_lock(self):
        write_fixture(self.root)
        state_path = self.root / ".devkit/manifest.json"
        state = json.loads(state_path.read_text())
        state["components"]["apps/main"]["development"]["owner"] = "managed"
        state_path.write_text(json.dumps(state))
        accept_runtime(self.root)
        pins = self.root / ".devkit/runtime/toolchains.env"
        pins.write_text(pins.read_text().replace(IMAGE, "node:missing@sha256:"+"a"*64))
        seal_runtime(self.root)
        (self.root / "pnpm-lock.yaml").unlink()
        for command in ("status", "logs", "down"):
            self.make(command)
        self.assertFalse((self.root / "node_modules").exists())
        self.assertFalse(list((self.root / ".devkit/cache").glob("*")))

    def test_guard_preserves_native_failure(self):
        name = self.owned_name()
        proc = self.guard(name, self.task_argv(name, "process.exit(42)"))
        output, _ = proc.communicate(timeout=12)
        self.assertEqual(proc.returncode, 42, output)
        self.assertIsNone(container(name))

    def test_guard_cancellation_after_ready_reaps_child(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=sig):
                name = self.owned_name()
                proc = self.guard(name, self.task_argv(name,
                    "const cp=require('node:child_process');cp.spawn(process.execPath,['-e',"
                    "'setTimeout(()=>{},25000)'],{stdio:'ignore'});console.log('READY');setTimeout(()=>{},25000)"))
                try:
                    wait_until(lambda: container(name) is not None and "READY" in run("docker", "logs", name, check=False).stdout)
                    pids = run("docker", "top", name, "-eo", "pid").stdout.splitlines()[1:]
                    stamps = {int(pid): Path(f"/proc/{pid.strip()}/stat").read_text().rsplit(")", 1)[1].split()[19] for pid in pids}
                    os.kill(proc.pid, sig)
                    output, _ = proc.communicate(timeout=12)
                    self.assertEqual(proc.returncode, 130 if sig == signal.SIGINT else 143, output)
                    self.assertIsNone(container(name))
                    for pid, stamp in stamps.items():
                        stat = Path(f"/proc/{pid}/stat")
                        self.assertFalse(stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[19] == stamp, f"process survived: {pid}")
                finally:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.communicate(timeout=12)

    def test_pre_ready_cancellation_stops_creator_before_delayed_create(self):
        # A deterministic creator barrier, not a lucky cancellation after READY.
        # The shell forks sleep, then would exec the actual pinned Docker run.
        name = self.owned_name()
        marker = self.base / "creator-started"
        child_pid = self.base / "creator-child"
        script = self.base / "creator.sh"
        script.write_text('#!/usr/bin/env bash\nset -e\nprintf started > "$1"\nshift\nsleep 1.5 &\nprintf "%s" "$!" > "$1"\nshift\nwait\nexec "$@"\n')
        argv = ["bash", str(script), str(marker), str(child_pid), *self.task_argv(name, "setTimeout(()=>{},25000)")]
        proc = self.guard(name, argv)
        try:
            wait_until(lambda: child_pid.exists())
            self.assertIsNone(container(name))
            os.kill(proc.pid, signal.SIGTERM)
            output, _ = proc.communicate(timeout=12)
            self.assertEqual(proc.returncode, 143, output)
            # Beyond the old creator delay: a late container would now be visible.
            time.sleep(1.7)
            self.assertIsNone(container(name))
            pid = int(child_pid.read_text())
            stat = Path(f"/proc/{pid}/stat")
            if stat.exists():
                self.assertEqual(stat.read_text().rsplit(")", 1)[1].split()[0], "Z", "creator child is still running")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.communicate(timeout=12)

    def test_pre_ready_inflight_create_is_observed_after_creator_reap(self):
        # Model a create request completing during client cancellation. Cleanup
        # before stopping the creator deterministically misses this container.
        name = self.owned_name()
        marker = self.base / "barrier"
        created = self.base / "created"
        script = self.base / "inflight.sh"
        script.write_text('''#!/usr/bin/env bash
set -e
marker=$1 created=$2
shift 2
trap '"$@" > "$created"; exit 143' TERM
printf ready > "$marker"
sleep 25 &
wait
''')
        create = ["docker", "create", "--name", name, "--label", f"{LABEL}={self.token}",
                  IMAGE, "node", "-e", "setTimeout(()=>{},25000)"]
        proc = self.guard(name, ["bash", str(script), str(marker), str(created), *create])
        try:
            wait_until(marker.exists)
            self.assertIsNone(container(name))
            os.kill(proc.pid, signal.SIGTERM)
            output, _ = proc.communicate(timeout=12)
            self.assertEqual(proc.returncode, 143, output)
            self.assertTrue(created.exists() and created.read_text().strip(), output)
            self.assertIsNone(container(name), "in-flight create completed after the final cleanup")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.communicate(timeout=12)

    def test_cleanup_verification_failure_is_visible(self):
        name = self.owned_name()
        fake = self.base / "fake-bin"
        fake.mkdir()
        failed = self.base / "daemon-failed"
        docker = fake / "docker"
        docker.write_text('#!/usr/bin/env bash\n[[ ! -f "$FAKE_FAILURE" ]] || exit 99\nexit 0\n')
        docker.chmod(0o755)
        e = env()
        e["PATH"] = str(fake) + os.pathsep + e["PATH"]
        e["FAKE_FAILURE"] = str(failed)
        result = run(str(ENGINE), "internal", "guard", name, self.token, "--",
                     "touch", str(failed), env=e, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot verify cleanup", result.stderr.lower())

    def test_make_cancellation_reaches_guard_and_own_processes(self):
        write_fixture(self.root)
        self.make("setup")
        (self.root / "apps/main/SLOW").write_text("slow")
        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        for sig, group in ((signal.SIGINT, True), (signal.SIGTERM, True), (signal.SIGTERM, False)):
            with self.subTest(signal=sig, group=group):
                proc = subprocess.Popen(["make", "--no-print-directory", "-C", str(self.root), "test"],
                    env=env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
                name = None
                try:
                    def ready():
                        nonlocal name
                        names = run("docker", "container", "ls", "--filter", "label=io.docouno.devkit.checkout=" + project,
                                    "--filter", "label=io.docouno.devkit.role=tool",
                                    "--format", "{{.Names}}").stdout.splitlines()
                        if names:
                            name = names[0]
                            if name not in self.resources:
                                self.resources.append(name)
                                self.tokens[name] = container(name)["Config"]["Labels"][LABEL]
                            return "READY" in run("docker", "logs", name, check=False).stdout
                        return False
                    wait_until(ready)
                    pids = run("docker", "top", name, "-eo", "pid").stdout.splitlines()[1:]
                    stamps = {int(pid): Path(f"/proc/{pid.strip()}/stat").read_text().rsplit(")", 1)[1].split()[19] for pid in pids}
                    (os.killpg if group else os.kill)(proc.pid, sig)
                    output, _ = proc.communicate(timeout=12)
                    self.assertNotEqual(proc.returncode, 0, output)
                    self.assertIsNone(container(name), output)
                    for pid, stamp in stamps.items():
                        stat = Path(f"/proc/{pid}/stat")
                        self.assertFalse(stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[19] == stamp,
                                         f"process survived cancellation: {pid}")
                finally:
                    if proc.poll() is None:
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.communicate(timeout=12)

    def test_dev_checkout_isolation_finite_logs_ports_and_preserved_volume(self):
        fixtures = []
        for index, parent in enumerate(("first", "parent with space")):
            root = self.base / parent / "checkout"
            write_fixture(root)
            project = "devkit-" + hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
            volume = f"devkit-runtime-test-{self.token}-data-{index}"
            name = project + "-main-1"
            self.resources.append(name)
            self.projects.append((project, root, volume))
            marker = "data-" + str(index)
            code = ("const fs=require('node:fs');if(!fs.existsSync('/state/value'))fs.writeFileSync('/state/value',"
                    + json.dumps(marker) + ");require('node:http').createServer((q,s)=>s.end('ok')).listen(3000,'0.0.0.0');console.log('READY')")
            compose = {"services": {"main": {"image": "${DEVKIT_NODE_IMAGE:?}", "init": True,
                "command": ["node", "-e", code], "ports": [{"target": 3000, "published": "0", "host_ip": "127.0.0.1"}],
                "labels": {LABEL: self.token, "io.docouno.devkit.checkout": "${DEVKIT_PROJECT_NAME:?}"},
                "volumes": [{"type": "volume", "source": "state", "target": "/state"}]}},
                "volumes": {"state": {"name": volume, "labels": {LABEL: self.token}}},
                "networks": {"default": {"labels": {LABEL: self.token}}}}
            (root / "compose.yaml").write_text(json.dumps(compose))
            # A project .env must not replace the accepted image at the boundary.
            (root / ".env").write_text("DEVKIT_NODE_IMAGE=nonexistent:should-never-pull\n")
            run("make", "--no-print-directory", "-C", str(root), "setup")
            run("make", "--no-print-directory", "-C", str(root), "up")
            fixtures.append((root, name, volume, marker))
        a, b = fixtures
        orphan = self.owned_name()
        run("docker", "run", "--detach", "--pull", "never", "--name", orphan,
            "--label", f"{LABEL}={self.token}", "--label", f"com.docker.compose.project={self.projects[0][0]}",
            "--label", "com.docker.compose.service=unmanaged-orphan", IMAGE,
            "node", "-e", "setTimeout(()=>{},25000)")
        before = container(b[1])["Id"]
        status = run("make", "--no-print-directory", "-C", str(a[0]), "status")
        self.assertIn("127.0.0.1:", status.stdout)
        logs = run("make", "--no-print-directory", "-C", str(a[0]), "logs", "tail=1")
        self.assertIn("READY", logs.stdout)
        run("make", "--no-print-directory", "-C", str(a[0]), "down")
        self.assertIsNone(container(a[1]))
        self.assertTrue(container(orphan)["State"]["Running"], "down removed an unmanaged orphan")
        self.assertEqual(container(b[1])["Id"], before)
        self.assertTrue(container(b[1])["State"]["Running"])
        self.assertEqual(run("docker", "volume", "inspect", a[2]).returncode, 0)
        conflict = run("make", "--no-print-directory", "-C", str(a[0]), "up", check=False)
        self.assertNotEqual(conflict.returncode, 0)
        self.assertIn("ownership conflict", conflict.stderr)
        run("docker", "rm", "--force", orphan)
        run("make", "--no-print-directory", "-C", str(a[0]), "up")
        self.assertEqual(run("docker", "exec", a[1], "node", "-e",
                             "process.stdout.write(require('node:fs').readFileSync('/state/value','utf8'))").stdout, a[3])

    def test_guard_refuses_existing_name_without_deleting_it(self):
        name = self.owned_name()
        run("docker", "run", "--pull", "never", "--detach", "--name", name,
            "--label", f"{LABEL}={self.token}", IMAGE, "node", "-e", "setTimeout(()=>{},25000)")
        before = container(name)["Id"]
        proc = self.guard(name, ["true"])
        output, _ = proc.communicate(timeout=8)
        self.assertNotEqual(proc.returncode, 0, output)
        self.assertEqual(container(name)["Id"], before)

    def test_zero_app_library_repository_and_package_library_mount_isolation(self):
        write_fixture(self.root, apps=(), packages=("lib",), package_profiles={"packages/lib": "ts-library"})
        lib_dir = self.root / "packages/lib"
        pkg_path = lib_dir / "package.json"
        pkg = json.loads(pkg_path.read_text())
        pkg["files"] = ["dist"]
        pkg["scripts"]["package"] = "node gate-pack.cjs"
        pkg_path.write_text(json.dumps(pkg, indent=2) + "\n")
        (lib_dir / "gate-pack.cjs").write_text(r'''
const fs = require('node:fs');
for (const ro of ['package.json', 'dist/index.js', '../../node_modules/probe-ro']) {
  let blocked = false;
  try { fs.writeFileSync(ro, 'ILLEGAL'); }
  catch (err) { if (['EROFS', 'EACCES'].includes(err.code)) blocked = true; else throw err; }
  if (!blocked) throw new Error('expected read-only mount during package task: ' + ro);
}
const manifest = JSON.parse(fs.readFileSync('package.json', 'utf8'));
const slug = manifest.name.replace(/^@/, '').replace(/\//g, '-');
const filename = `${slug}-${manifest.version}.tgz`;
fs.writeFileSync(`release/${filename}`, 'TARBALL_FIXTURE\n');
fs.writeFileSync('release/package-receipt.json', JSON.stringify({
  name: manifest.name,
  version: manifest.version,
  filename
}, null, 2) + '\n');
console.log('PACKED ' + filename);
''')
        accept_runtime(self.root, native=True, package_profiles={"packages/lib": "ts-library"})

        self.make("setup")
        for target in ("check", "test", "build"):
            self.assertIn(f"GATE lib {target}", self.make(target).stdout)
        for service_target in ("status", "logs", "down"):
            self.assertEqual(self.make(service_target).returncode, 0)

        for dev_target in ("dev", "up"):
            failed_dev = self.make(dev_target, check=False)
            self.assertNotEqual(failed_dev.returncode, 0)
            self.assertIn("Project has no runnable apps; add a playground or app with devkit add-app",
                          failed_dev.stderr)

        no_pkg = self.make("package", check=False)
        self.assertNotEqual(no_pkg.returncode, 0)
        self.assertIn('No packageable components found; set "private": false in packages/lib/package.json and run devkit sync',
                      no_pkg.stderr)
        priv_pkg = self.make("package", "package=lib", check=False)
        self.assertNotEqual(priv_pkg.returncode, 0)
        self.assertIn('Package packages/lib has "private": true in package.json; set "private": false and run devkit sync before packaging',
                      priv_pkg.stderr)

        # Switch to publishable mode ("private": false), bump version via devkit exec --write, setup and package.
        pkg["name"] = "@corp/sdk"
        pkg["private"] = False
        pkg_path.write_text(json.dumps(pkg, indent=2) + "\n")
        accept_runtime(self.root, native=True, package_profiles={"packages/lib": "ts-library"})
        self.make("setup")
        run(str(ENGINE), "exec", "--root", str(self.root), "--component", "packages/lib", "--write",
            "--", "npm", "version", "0.2.0", "--no-git-tag-version")
        self.assertEqual(json.loads(pkg_path.read_text())["version"], "0.2.0")
        self.assertIn("dependencies are absent/stale", self.make("package", check=False).stderr)
        self.make("setup")
        packed = self.make("package")
        self.assertIn("PACKED corp-sdk-0.2.0.tgz", packed.stdout)
        self.assertTrue((lib_dir / "release/corp-sdk-0.2.0.tgz").is_file())
        receipt = json.loads((lib_dir / "release/package-receipt.json").read_text())
        self.assertEqual(receipt["name"], "@corp/sdk")
        self.assertEqual(receipt["version"], "0.2.0")

    def test_private_gitlab_https_san_registry_with_custom_ca_and_token_isolation(self):
        secret_token = "glpat-runtime-secret-token-777"
        reg_dir = self.base / "gitlab-registry"
        pkg_src = self.base / "token-lib-src"
        certs_dir = self.base / "certs"
        for d in (reg_dir, pkg_src, certs_dir):
            d.mkdir(parents=True)

        # Build authentic @corp/token-lib@1.0.0 tarball via pinned Node image.
        (pkg_src / "package.json").write_text(json.dumps({
            "name": "@corp/token-lib",
            "version": "1.0.0",
            "main": "./index.cjs",
            "exports": {".": "./index.cjs"}
        }, indent=2) + "\n")
        (pkg_src / "index.cjs").write_text("module.exports = { value: 'from-private-gitlab-registry' };\n")
        fixture_tool(pkg_src, (
            "import {spawnSync} from 'node:child_process';"
            "const r=spawnSync('npm',['pack','--json','--pack-destination','/fixture'],{stdio:'inherit'});"
            "process.exit(r.status??1)"
        ))
        tarball_path = pkg_src / "corp-token-lib-1.0.0.tgz"
        tarball_bytes = tarball_path.read_bytes()
        shutil.copy2(tarball_path, reg_dir / "corp-token-lib-1.0.0.tgz")
        import base64
        tarball_shasum = hashlib.sha1(tarball_bytes).hexdigest()
        tarball_integrity = "sha512-" + base64.b64encode(hashlib.sha512(tarball_bytes).digest()).decode()

        # Generate Root CA first, launch container to discover its exact bridge IP, then sign SAN server cert.
        ca_key = certs_dir / "ca.key"
        ca_pem = certs_dir / "ca.pem"
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(ca_key), "-out", str(ca_pem), "-days", "2",
            "-subj", "/CN=Devkit Test Root CA")

        (reg_dir / "server.cjs").write_text(r'''
const fs = require('node:fs');
const https = require('node:https');

const expectedAuth = 'Bearer ' + process.env.EXPECTED_TOKEN;
const prefix = '/api/v4/projects/7/packages/npm';
const tarball = fs.readFileSync('/registry/corp-token-lib-1.0.0.tgz');

function waitForCerts() {
  if (!fs.existsSync('/registry/server.pem') || !fs.existsSync('/registry/server.key')) {
    setTimeout(waitForCerts, 30);
    return;
  }
  const server = https.createServer({
    cert: fs.readFileSync('/registry/server.pem'),
    key: fs.readFileSync('/registry/server.key'),
  }, (req, res) => {
    if (req.headers.authorization !== expectedAuth) {
      res.writeHead(401, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: 'unauthorized' }));
      return;
    }
    const baseUrl = `https://${req.headers.host}${prefix}`;
    const url = req.url.split('?')[0];
    if (url === `${prefix}/@corp%2ftoken-lib` || url === `${prefix}/@corp%2Ftoken-lib` || url === `${prefix}/@corp/token-lib`) {
      const tarballUrl = `${baseUrl}/@corp/token-lib/-/@corp/token-lib-1.0.0.tgz`;
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        name: '@corp/token-lib',
        'dist-tags': { latest: '1.0.0' },
        versions: {
          '1.0.0': {
            name: '@corp/token-lib',
            version: '1.0.0',
            main: './index.cjs',
            dist: {
              tarball: tarballUrl,
              shasum: process.env.TARBALL_SHASUM,
              integrity: process.env.TARBALL_INTEGRITY,
            },
          },
        },
      }));
      return;
    }
    if (url === `${prefix}/@corp/token-lib/-/@corp/token-lib-1.0.0.tgz`) {
      res.writeHead(200, { 'content-type': 'application/octet-stream' });
      res.end(tarball);
      return;
    }
    res.writeHead(404);
    res.end('not found: ' + url);
  });
  server.listen(8443, '0.0.0.0', () => console.log('GITLAB_REGISTRY_READY'));
}
waitForCerts();
''')

        reg_name = self.owned_name()
        run("docker", "run", "--detach", "--pull", "never", "--name", reg_name,
            "--label", f"{LABEL}={self.token}", "--network", "bridge",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--volume", f"{reg_dir}:/registry:ro,z",
            "--env", f"EXPECTED_TOKEN={secret_token}",
            "--env", f"TARBALL_SHASUM={tarball_shasum}",
            "--env", f"TARBALL_INTEGRITY={tarball_integrity}",
            IMAGE, "node", "/registry/server.cjs")
        bridge_ip = container(reg_name)["NetworkSettings"]["Networks"]["bridge"]["IPAddress"]
        self.assertTrue(bridge_ip, "missing bridge IP for private registry container")

        srv_key = certs_dir / "server.key"
        srv_csr = certs_dir / "server.csr"
        ext_cfg = certs_dir / "san.cnf"
        ext_cfg.write_text(f"subjectAltName=IP:{bridge_ip},DNS:gitlab.registry.test\nextendedKeyUsage=serverAuth\n")
        run("openssl", "req", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(srv_key), "-out", str(srv_csr),
            "-subj", f"/CN={bridge_ip}")
        srv_pem_tmp = certs_dir / "server.pem"
        run("openssl", "x509", "-req", "-in", str(srv_csr),
            "-CA", str(ca_pem), "-CAkey", str(ca_key), "-CAcreateserial",
            "-out", str(srv_pem_tmp), "-days", "2", "-extfile", str(ext_cfg))
        shutil.copy2(srv_key, reg_dir / "server.key")
        shutil.copy2(srv_pem_tmp, reg_dir / "server.pem")
        wait_until(lambda: "GITLAB_REGISTRY_READY" in run("docker", "logs", reg_name, check=False).stdout)

        # Build project with BOTH Node (apps/main) and Rust (apps/api) components.
        write_fixture(self.root, apps=("main",))
        shutil.copytree(REPO / "templates/rust-api", self.root / "apps/api", ignore=shutil.ignore_patterns("target"))
        install_rust_workspace(self.root, "apps/api")
        (self.root / "apps/api/tests/secret_isolation.rs").write_text(
            "#[test]\n"
            "fn private_npm_tokens_and_ca_never_enter_rust_containers() {\n"
            "    assert!(\n"
            '        std::env::var("GITLAB_NPM_TOKEN").is_err(),\n'
            '        "GITLAB_NPM_TOKEN leaked to Rust container"\n'
            "    );\n"
            "    assert!(\n"
            '        std::env::var("NODE_EXTRA_CA_CERTS").is_err(),\n'
            '        "NODE_EXTRA_CA_CERTS leaked to Rust container"\n'
            "    );\n"
            "    assert!(\n"
            '        !std::path::Path::new("/devkit/ca.pem").exists(),\n'
            '        "/devkit/ca.pem mounted in Rust container"\n'
            "    );\n"
            "}\n"
        )
        (self.root / "apps/main/gate.cjs").write_text(
            (self.root / "apps/main/gate.cjs").read_text() + r'''
if (process.env.GITLAB_NPM_TOKEN !== 'devkit-offline-unused') {
  throw new Error('offline Node task saw unexpected GITLAB_NPM_TOKEN: ' + process.env.GITLAB_NPM_TOKEN);
}
if (process.env.NODE_EXTRA_CA_CERTS || fs.existsSync('/devkit/ca.pem')) {
  throw new Error('offline Node task mounted CA cert unexpectedly');
}
const priv = require('@corp/token-lib');
if (priv.value !== 'from-private-gitlab-registry') {
  throw new Error('unexpected @corp/token-lib payload');
}
''')
        registry_url = f"https://{bridge_ip}:8443/api/v4/projects/7/packages/npm/"
        nerf = f"//{bridge_ip}:8443/api/v4/projects/7/packages/npm/"
        (self.root / ".npmrc").write_text(
            f"@corp:registry={registry_url}\n"
            f"{nerf}:_authToken=${{GITLAB_NPM_TOKEN}}\n"
            f"{nerf}:always-auth=true\n"
        )
        accept_runtime(self.root, native=True)

        # 1. Missing GITLAB_NPM_TOKEN fails closed before container launch.
        no_tok_env = env()
        no_tok_env["DEVKIT_CA_CERT"] = str(ca_pem)
        missing_tok = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main",
                          "--write", "--network", "bridge", "--prepare", "--",
                          "pnpm", "add", "@corp/token-lib@1.0.0", "--save-exact",
                          env=no_tok_env, check=False, timeout=90)
        self.assertNotEqual(missing_tok.returncode, 0)
        self.assertIn("Missing environment variable GITLAB_NPM_TOKEN required by .npmrc", missing_tok.stderr)

        # 2. Missing DEVKIT_CA_CERT fails TLS verification (strict-ssl remains enforced).
        no_ca_env = env()
        no_ca_env["GITLAB_NPM_TOKEN"] = secret_token
        missing_ca = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main",
                         "--write", "--network", "bridge", "--prepare", "--",
                         "pnpm", "add", "@corp/token-lib@1.0.0", "--save-exact",
                         env=no_ca_env, check=False, timeout=90)
        self.assertNotEqual(missing_ca.returncode, 0)

        # 3. With DEVKIT_CA_CERT + GITLAB_NPM_TOKEN, install & lock @corp/token-lib, then run full setup + offline gates.
        auth_env = env()
        auth_env["DEVKIT_CA_CERT"] = str(ca_pem)
        auth_env["GITLAB_NPM_TOKEN"] = secret_token
        installed = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main",
            "--write", "--network", "bridge", "--prepare", "--",
            "pnpm", "add", "@corp/token-lib@1.0.0", "--save-exact", "--ignore-scripts",
            env=auth_env, timeout=120)
        self.assertNotIn("Ignored project-level auth setting", installed.stdout + installed.stderr)
        readonly = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main", "--network", "bridge", "--",
                       "npm", "view", "@corp/token-lib", "version", env=auth_env, timeout=90)
        self.assertEqual(readonly.stdout.strip(), "1.0.0")
        self.assertNotIn("Ignored project-level auth setting", readonly.stdout + readonly.stderr)
        accept_runtime(self.root, native=False)

        self.make("setup", env=auth_env, timeout=240)
        for target in ("check", "test", "build"):
            out = self.make(target, env=auth_env, timeout=240).stdout
            self.assertIn(f"GATE main {target}", out)

        # 4. Verify direct .devkit/runtime/devkit.sh exec CLI forwarding & component .npmrc rejection.
        sh_exec = run("sh", str(self.root / ".devkit/runtime/devkit.sh"), "exec", "--component", "apps/main",
                      "--", "node", "-e", "process.stdout.write('SH_EXEC_OK')", env=auth_env)
        self.assertEqual(sh_exec.stdout, "SH_EXEC_OK")

        comp_npmrc = self.root / "apps/main/.npmrc"
        comp_npmrc.write_text("strict-ssl=false\n")
        try:
            bad_exec = run(str(ENGINE), "exec", "--root", str(self.root), "--component", "apps/main",
                           "--", "node", "-v", env=auth_env, check=False)
            self.assertNotEqual(bad_exec.returncode, 0)
            self.assertIn("workspace context: apps/main/.npmrc", bad_exec.stderr)
        finally:
            comp_npmrc.unlink(missing_ok=True)

        # 5. Verify secret_token is absent from ALL files under checkout (including pnpm-lock.yaml, .npmrc, .devkit, node_modules).
        lock_text = (self.root / "pnpm-lock.yaml").read_text()
        self.assertIn(f"{registry_url}@corp/token-lib/-/@corp/token-lib-1.0.0.tgz", lock_text)
        for file_path in self.root.rglob("*"):
            if file_path.is_file() and not file_path.is_symlink():
                data = file_path.read_bytes()
                self.assertNotIn(secret_token.encode(), data, f"Secret token leaked into {file_path}")

    def test_shared_locks_adaptive_queuing_describe_enrichment_and_lockfree_doctor(self):
        import fcntl
        write_fixture(self.root, ("main",), ("lib",), package_profiles={"packages/lib": "ts-library"})
        state_path = self.root / ".devkit/manifest.json"
        state = json.loads(state_path.read_text())
        state["components"]["apps/main"]["development"]["owner"] = "managed"
        state_path.write_text(json.dumps(state))
        accept_runtime(self.root, native=True, package_profiles={"packages/lib": "ts-library"})

        # Cold-safe make help works and documents flags and diagnostic commands.
        help_out = self.make("help").stdout
        for token in ("headless=1", "follow=1", "tail=100", "make sync", "make info", "make doctor", "make exec", "Registered apps: main", "Registered packages: lib"):
            self.assertIn(token, help_out)

        # Offline CLI invocation with cold engine cache refuses network download cleanly.
        cold_cache = self.base / "cold-cache"
        cold_env = dict(os.environ, DEVKIT_CACHE_DIR=str(cold_cache), CI="true")
        cold_env.pop("DEVKIT_ENGINE_PATH", None)
        cold_cli = run("sh", str(self.root / ".devkit/runtime/devkit.sh"), "cli", "--offline", "describe", str(self.root),
                       env=cold_env, check=False)
        self.assertNotEqual(cold_cli.returncode, 0)
        self.assertIn("the accepted engine is unavailable; run make setup", cold_cli.stderr)

        self.make("setup")

        # Simulate umask 0002 Git clone / worktree modes (0o664 regular, 0o775 executable) and run
        # Make gates + devkit.sh cli subcommands without global devkit on PATH.
        for managed_file in (self.root / ".devkit").rglob("*"):
            if managed_file.is_file() and not managed_file.is_symlink() and "state" not in managed_file.parts and "cache" not in managed_file.parts:
                cur_mode = managed_file.stat().st_mode & 0o777
                managed_file.chmod(0o775 if (cur_mode & 0o111) else 0o664)
        self.make("check")
        self.make("doctor")
        cli_desc = run("sh", str(self.root / ".devkit/runtime/devkit.sh"), "cli", "describe", str(self.root), "--json")
        self.assertTrue(json.loads(cli_desc.stdout)["ok"])
        cli_doc = run("sh", str(self.root / ".devkit/runtime/devkit.sh"), "cli", "doctor", str(self.root), "--json")
        self.assertTrue(json.loads(cli_doc.stdout)["ok"])

        # Invalid Make selector prints registered apps and packages instead of 'No rule to make target'.
        bad_sel = self.make("check", "app=absent", check=False)
        self.assertNotEqual(bad_sel.returncode, 0)
        self.assertNotIn("No rule to make target", bad_sel.stderr)
        self.assertIn("registered apps: main; registered packages: lib", bad_sel.stderr)

        # Enriched positional devkit describe makes 0 Docker calls.
        fake_bin = self.base / "no-docker-bin"
        fake_bin.mkdir()
        docker_log = self.base / "describe-docker.log"
        fake_docker = fake_bin / "docker"
        fake_docker.write_text(f"#!/bin/sh\necho called >> {docker_log}\nexit 99\n")
        fake_docker.chmod(0o755)
        no_docker_env = dict(env(), PATH=f"{fake_bin}:{os.environ['PATH']}")
        desc_res = run(str(ENGINE), "describe", str(self.root), "--json", env=no_docker_env)
        self.assertFalse(docker_log.exists(), "devkit describe invoked Docker")
        desc = json.loads(desc_res.stdout)["result"]
        self.assertTrue(desc["composeProject"].startswith("devkit-"))
        self.assertEqual(desc["components"]["apps/main"]["selector"], "app=main")
        self.assertEqual(desc["components"]["apps/main"]["exposedContainerPort"], 8080)
        self.assertFalse(desc["components"]["apps/main"]["packageable"])
        self.assertEqual(desc["components"]["packages/lib"]["selector"], "package=lib")
        self.assertIsNone(desc["components"]["packages/lib"]["exposedContainerPort"])
        self.assertEqual(desc["receipts"], {
            "nodeWorkspaceReady": True,
            "rustImageReady": False,
            "rustWorkspaceReady": False,
            "desktopImageReady": False,
            "preparedPlatform": "linux/" + linux_arch(),
            "helperReady": True,
            "helperError": None,
            "ready": True,
        })

        # Concurrent LOCK_SH readers succeed in parallel while an external LOCK_SH is also held.
        lock_path = self.root / ".devkit/state/task.lock"
        lock_path.write_text("LOCK CONTENT MUST SURVIVE\n")
        with lock_path.open("r+") as shared_holder:
            fcntl.flock(shared_holder, fcntl.LOCK_SH | fcntl.LOCK_NB)
            procs = [
                subprocess.Popen([str(ENGINE), "describe", str(self.root), "--json"],
                                 env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True),
                subprocess.Popen([str(ENGINE), "status", str(self.root), "--json"],
                                 env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True),
                subprocess.Popen(["make", "--no-print-directory", "-C", str(self.root), "doctor"],
                                 env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True),
            ]
            for proc in procs:
                out, err = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 0, f"shared reader failed: {err}\n{out}")

        # Raw external LOCK_EX without task.owner.json fails make doctor in < 1.5s while devkit doctor --json succeeds lock-free.
        with lock_path.open("r+") as ex_holder:
            fcntl.flock(ex_holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            t0 = time.monotonic()
            blocked_doc = self.make("doctor", check=False)
            elapsed = time.monotonic() - t0
            self.assertNotEqual(blocked_doc.returncode, 0)
            self.assertLess(elapsed, 2.0)
            self.assertIn("Another devkit operation owns this checkout", blocked_doc.stderr)
            self.assertEqual(lock_path.read_text(), "LOCK CONTENT MUST SURVIVE\n")

            top_doc = run(str(ENGINE), "doctor", str(self.root), "--json")
            top_payload = json.loads(top_doc.stdout)
            self.assertTrue(top_payload["ok"], top_doc.stdout)
            self.assertEqual(len(top_payload["result"]["checks"]), 6)
        self.assertEqual(lock_path.read_text(), "LOCK CONTENT MUST SURVIVE\n")

        # Two parallel make check runs with live task.owner.json serialize cleanly and both exit 0.
        gate_js = self.root / "apps/main/gate.cjs"
        gate_js.write_text(gate_js.read_text() + "\nif (action === 'check' && fs.existsSync('HOLD_CHECK')) { Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 900); }\n")
        (self.root / "apps/main/HOLD_CHECK").write_text("1\n")
        p1 = subprocess.Popen(["make", "--no-print-directory", "-C", str(self.root), "check", "app=main"],
                              env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            wait_until(lambda: (self.root / ".devkit/state/task.owner.json").is_file(), timeout=10)
            p2 = subprocess.Popen(["make", "--no-print-directory", "-C", str(self.root), "check", "app=main"],
                                  env=env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            out1, err1 = p1.communicate(timeout=45)
            out2, err2 = p2.communicate(timeout=45)
            self.assertEqual(p1.returncode, 0, err1)
            self.assertEqual(p2.returncode, 0, err2)
            self.assertIn("GATE main check", out1)
            self.assertIn("GATE main check", out2)
            self.assertIn("waiting for active checkout operation", err2)
            self.assertFalse((self.root / ".devkit/state/task.owner.json").exists())
        finally:
            if p1.poll() is None:
                p1.kill()
                p1.communicate(timeout=5)

    def test_port_discovery_status_json_logs_follow_lock_drop_and_running_setup_guard(self):
        import urllib.request
        write_fixture(self.root, ("main",))
        pkg_path = self.root / "apps/main/package.json"
        pkg = json.loads(pkg_path.read_text())
        pkg["scripts"]["dev"] = "node server.cjs"
        pkg_path.write_text(json.dumps(pkg) + "\n")
        (self.root / "apps/main/server.cjs").write_text(
            "require('node:http').createServer((req,res)=>res.end('DEV_PORT_OK')).listen(8080,'0.0.0.0',()=>console.log('SERVER_LISTENING'));\n"
        )
        accept_runtime(self.root, native=True)
        state_path = self.root / ".devkit/manifest.json"
        state = json.loads(state_path.read_text())
        state["components"]["apps/main"]["development"]["owner"] = "managed"
        state_path.write_text(json.dumps(state))
        accept_runtime(self.root, native=True)

        project = "devkit-" + hashlib.sha256(str(self.root.resolve()).encode()).hexdigest()[:16]
        svc_container = project + "-main-1"
        self.resources.append(svc_container)
        self.projects.append((project, self.root, "unused-volume-" + self.token))
        labels = {LABEL: self.token}
        (self.root / "compose.yaml").write_text(json.dumps({
            "services": {"main": {"labels": labels}},
            "networks": {"default": {"labels": labels}},
        }))

        environment = dict(env(), DEVKIT_PREVIEW_URL_TEMPLATE="https://{port}-{service}.preview.example.test")
        self.make("setup", env=environment)
        logs_proc = None
        try:
            up_out = self.make("up", env=environment).stdout
            match = re.search(r"Service main \(apps/main\): (http://127\.0\.0\.1:\d+)", up_out)
            self.assertIsNotNone(match, f"expected Service URL in make up output: {up_out}")
            url = match.group(1)
            wait_until(lambda: urllib.request.urlopen(url, timeout=2).read() == b"DEV_PORT_OK", timeout=10)

            published = int(url.rsplit(":", 1)[1])
            preview = f"https://{published}-main.preview.example.test"
            self.assertIn(preview, up_out)
            status_res = run(str(ENGINE), "status", str(self.root), "--json", env=environment)
            status_json = json.loads(status_res.stdout)["result"]
            self.assertEqual(status_json["composeProject"], project)
            self.assertEqual(len(status_json["services"]), 1)
            self.assertEqual(status_json["services"][0]["service"], "main")
            self.assertEqual(status_json["services"][0]["component"], "apps/main")
            self.assertIn(url, status_json["services"][0]["urls"])
            self.assertIn(preview, status_json["services"][0]["previewUrls"])
            changed = dict(environment, DEVKIT_PREVIEW_URL_TEMPLATE="https://changed-{port}-{service}.preview.example.test")
            pending = json.loads(run(str(ENGINE), "status", str(self.root), "--json", env=changed).stdout)["result"]["services"][0]
            self.assertTrue(pending["pendingRestart"])
            self.assertIn(preview, pending["previewUrls"])
            self.assertIn("Preview settings pending restart", self.make("status", env=changed).stdout)

            # Running make setup while dev services are running refuses cleanly without removing node-workspace.lock.
            blocked_setup = self.make("setup", check=False)
            self.assertNotEqual(blocked_setup.returncode, 0)
            self.assertIn("Development services are running; stop them with 'make down' before running 'make setup'",
                          blocked_setup.stderr)
            self.assertTrue((self.root / ".devkit/state/node-workspace.lock").is_file())

            # make logs follow=1 drops task.lock before streaming so concurrent make check succeeds immediately.
            logs_proc = subprocess.Popen(
                ["make", "--no-print-directory", "-C", str(self.root), "logs", "follow=1", "tail=10"],
                env=env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
            )
            wait_until(lambda: logs_proc.poll() is None, timeout=5)
            time.sleep(0.3)
            self.assertIsNone(logs_proc.poll(), "logs follow=1 exited prematurely")
            check_out = self.make("check").stdout
            self.assertIn("GATE main check", check_out)
            os.killpg(logs_proc.pid, signal.SIGTERM)
            logs_proc.communicate(timeout=10)
            ledger = self.root / ".devkit/state/stand.active"
            recorded = ledger.read_bytes()
            ledger.unlink()
            denied = self.base / "lost-ledger-bin"
            denied.mkdir()
            trace = self.base / "lost-ledger-docker"
            (denied / "docker").write_text("#!/bin/sh\nprintf docker >> \"$CLEANUP_DOCKER_TRACE\"\nexit 97\n")
            (denied / "docker").chmod(0o755)
            lost = dict(environment, PATH=str(denied) + os.pathsep + environment["PATH"], CLEANUP_DOCKER_TRACE=str(trace))
            try:
                for args in (("down",), ("down", "cleanup=1")):
                    refused = self.make(*args, env=lost, check=False)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("actor history", refused.stderr)
                self.assertFalse(trace.exists())
                self.assertTrue((self.root / ".devkit/state/ports.json").exists())
            finally:
                ledger.write_bytes(recorded)
            self.assertTrue(container(svc_container)["State"]["Running"])
            different_owner = json.loads(recorded)
            different_owner["owner"]["key"] = "0" * 64
            ledger.write_text(json.dumps(different_owner))
            try:
                for args in (("down",), ("down", "cleanup=1")):
                    refused = self.make(*args, env=lost, check=False)
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn("Stand actor history differs from lease ownership", refused.stderr)
                    self.assertFalse(trace.exists())
                self.assertTrue(container(svc_container)["State"]["Running"])
            finally:
                ledger.write_bytes(recorded)
            self.make("down", env=environment)
            stopped = json.loads(run(str(ENGINE), "status", str(self.root), "--json", env=environment).stdout)["result"]
            self.assertEqual(stopped["services"], [])
            self.assertEqual(stopped["standPorts"][0]["first"], published)
            self.assertEqual(stopped["standPorts"][0]["state"], "reserved")
            self.assertIn("Leased main:", self.make("status", env=environment).stdout)
            self.make("up", env=environment)
            (self.root / "compose.yaml").write_text("services:\n  main:\n    ports: !reset []\n    labels: " + json.dumps(labels) + "\nnetworks:\n  default:\n    labels: " + json.dumps(labels) + "\n")
            self.make("up", env=environment)
            actual = container(svc_container)
            self.assertFalse(any(actual["NetworkSettings"]["Ports"].values()))
            self.assertEqual(json.loads((self.root / ".devkit/state/ports.json").read_text())["groups"], [])
            self.make("down", "cleanup=1", env=environment)

        finally:
            if logs_proc is not None and logs_proc.poll() is None:
                os.killpg(logs_proc.pid, signal.SIGTERM)
                logs_proc.communicate(timeout=10)
            self.make("down", check=False)

    def test_headless_task_omits_electron_cache_and_electron_task_verifies_seccomp_digest(self):
        write_fixture(self.root)
        fresh_cache = self.base / "headless-cache"
        isolated = dict(env(), DEVKIT_CACHE_DIR=str(fresh_cache))
        self.make("setup", env=isolated)
        self.make("check", env=isolated)
        self.make(
            "exec",
            "command=sh -c 'test -z \"${ELECTRON_CACHE:-}\" && test ! -e /cache/electron'",
            env=isolated,
        )
        self.assertFalse(
            (fresh_cache / "electron").exists(),
            "headless tasks must not create the host Electron cache directory",
        )

        # Verify desktop-seccomp.json digest is rechecked before docker run even
        # when tampered after admission during image inspection.
        accept_runtime(self.root, native=False, package_profiles={"apps/main": "electron"})
        desc = json.loads(run(str(ENGINE), "describe", str(self.root), "--json", env=isolated).stdout)["result"]
        node_files = {k: v for k, v in desc["inputs"]["files"].items() if not k.endswith("Cargo.toml")}
        node_inputs = hashlib.sha256(json.dumps({
            "domain": "devkit-node-inputs-v1",
            "files": node_files,
            "directories": desc["inputs"]["directories"],
        }, separators=(",", ":")).encode()).hexdigest()
        platform = f"linux/{linux_arch()}"
        node_receipt = hashlib.sha256(f"{desc['releaseIdentity']}\n{platform}\n{node_inputs}".encode()).hexdigest()
        (self.root / ".devkit/state/node-workspace.lock").write_text(json.dumps({
            "schemaVersion": 1,
            "platform": platform,
            "digest": node_receipt,
        }) + "\n")
        desktop_pin = hashlib.sha256(
            (self.root / ".devkit/runtime/desktop.Dockerfile").read_bytes()
        ).hexdigest()
        desktop_id = "sha256:" + "e" * 64
        (self.root / ".devkit/state/desktop-image.json").write_text(json.dumps({
            "schemaVersion": 1,
            "platform": platform,
            "imageId": desktop_id,
            "recipeSha256": desktop_pin,
        }) + "\n")
        fake_bin = self.base / "tamper-seccomp-bin"
        fake_bin.mkdir()
        docker_run_log = self.base / "tamper-docker-run.log"
        seccomp_path = self.root / ".devkit/runtime/desktop-seccomp.json"
        real_docker = shutil.which("docker")
        (fake_bin / "docker").write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "case \"$1 ${2:-}\" in\n"
            "  'image inspect')\n"
            "    for arg in \"$@\"; do\n"
            f"      if [ \"$arg\" = \"{desktop_id}\" ]; then\n"
            f"        printf '{{\"defaultAction\":\"SCMP_ACT_ALLOW\"}}\\n' > \"{seccomp_path}\"\n"
            f"        printf '{desktop_id}\\n{platform}\\n{desktop_pin}\\n{platform}\\n'\n"
            "        exit 0\n"
            "      fi\n"
            "    done\n"
            f"    exec \"{real_docker}\" \"$@\"\n"
            "    ;;\n"
            "  'run '*)\n"
            f"    echo ran >> \"{docker_run_log}\"\n"
            "    exit 99\n"
            "    ;;\n"
            f"  *) exec \"{real_docker}\" \"$@\" ;;\n"
            "esac\n"
        )
        (fake_bin / "docker").chmod(0o755)
        tamper_env = dict(isolated, PATH=f"{fake_bin}:{os.environ['PATH']}")
        refused = self.make("check", "app=main", env=tamper_env, check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn(
            "Managed desktop-seccomp.json differs from the accepted profile",
            refused.stderr,
        )
        self.assertFalse(
            docker_run_log.exists(),
            "docker run executed with a tampered desktop-seccomp.json",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
