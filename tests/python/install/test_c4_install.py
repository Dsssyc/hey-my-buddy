"""Pinned c4 installation using disposable binaries and an HTTP mirror."""
from contextlib import contextmanager
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from fake_executable import make_fake_executable
from hey_my_buddy.errors import BoardError
from hey_my_buddy.install import c4_install
from hey_my_buddy.protocol import c4_relay


@contextmanager
def mirror(root):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


class C4InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        executable = make_fake_executable(self.root / "fake-bin", "c4", source="print('c4 0.9.0-rc.8')\n")
        self.binary = executable.read_bytes()
        (self.root / "asset").write_bytes(self.binary)
        self.item = {"filename": "asset", "bytes": len(self.binary), "sha256": hashlib.sha256(self.binary).hexdigest()}
        self.manifest = {**c4_install._MANIFEST, "platforms": {c4_install.platform_key(): self.item}}
        for target, name in ((c4_install, "data_root"), (c4_relay, "data_root")):
            p = patch.object(target, name, return_value=self.root / "data")
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(c4_install, "_MANIFEST", self.manifest)
        p.start()
        self.addCleanup(p.stop)
        c4_relay._c4_status_cache.clear()

    def test_mirror_integrity_atomic_install_and_idempotence(self):
        with mirror(self.root) as url:
            result = c4_install.install({"baseUrl": url})
            target = self.root / "data/bin" / ("c4.exe" if os.name == "nt" else "c4")
            self.assertEqual(target.read_bytes(), self.binary)
            if os.name != "nt":
                self.assertEqual(target.stat().st_mode & 0o777, 0o755)
            self.assertEqual(result["version"], "0.9.0-rc.8")
            self.assertTrue(result["verifiedByManifest"])
            self.assertFalse(c4_install.install({"baseUrl": url})["installed"])
            for changed in (b"bad", b"x" * len(self.binary)):
                (self.root / "asset").write_bytes(changed)
                with self.assertRaises(BoardError) as error:
                    c4_install.install({"baseUrl": url, "force": True})
                self.assertEqual(error.exception.code, "C4_INTEGRITY_FAILED")
                self.assertEqual(target.read_bytes(), self.binary)
            self.assertEqual(list(target.parent.glob(".c4-*")), [])

    def test_offline_file_and_cached_probe(self):
        result = c4_install.install({"fromFile": str(self.root / "asset")})
        self.assertEqual(result["source"], "from-file")
        self.assertFalse(result["verifiedByManifest"])
        c4_relay._c4_status_cache.clear()
        with patch.object(c4_relay, "_probe_c4_binary", wraps=c4_relay._probe_c4_binary) as probe:
            first = c4_relay.cached_c4_status()
            second = c4_relay.cached_c4_status()
            self.assertEqual(first, second)
            self.assertEqual(probe.call_count, 1)
            c4_relay.cached_c4_status(refresh=True)
            self.assertEqual(probe.call_count, 2)

    def test_explicit_file_is_used_even_when_c4_is_already_installed(self):
        c4_install.install({"fromFile": str(self.root / "asset")})
        result = c4_install.install({"fromFile": str(self.root / "asset")})
        self.assertTrue(result["installed"])
        self.assertEqual(result["source"], "from-file")
        self.assertFalse(result["verifiedByManifest"])

    def test_a_newer_manifest_replaces_an_older_compatible_install(self):
        c4_install.install({"fromFile": str(self.root / "asset")})
        newer = make_fake_executable(self.root / "new-bin", "c4", source="print('c4 0.9.0-rc.9')\n").read_bytes()
        (self.root / "asset").write_bytes(newer)
        self.item.update(bytes=len(newer), sha256=hashlib.sha256(newer).hexdigest())
        self.manifest["version"] = "0.9.0-rc.9"
        with mirror(self.root) as url:
            result = c4_install.install({"baseUrl": url})
        self.assertTrue(result["installed"])
        self.assertEqual(result["version"], "0.9.0-rc.9")

    def test_unsupported_offline_version_cannot_replace_the_installed_binary(self):
        c4_install.install({"fromFile": str(self.root / "asset")})
        target = self.root / "data/bin" / ("c4.exe" if os.name == "nt" else "c4")
        old = make_fake_executable(self.root / "old-bin", "c4", source="print('c4 0.9.0-rc.6')\n")
        with self.assertRaises(BoardError) as error:
            c4_install.install({"fromFile": str(old)})
        self.assertEqual(error.exception.code, "C4_VERSION_UNSUPPORTED")
        self.assertEqual(target.read_bytes(), self.binary)
        self.assertEqual(list(target.parent.glob('.c4-*')), [])
