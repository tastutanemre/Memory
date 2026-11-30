"""add_threads: ayni harness'in paralel oturumlari birbirinin acik konusunu kapatmamali."""

import json
import subprocess
import sys

from _helpers import MEM_PY, IsolatedCase

from mem import vault
from mem.mcp_server import TOOLS, McpServer
from mem.vault import VaultError


def _threads(root):
    return (root / "projects/svc/Acik-Konular.md").read_text(encoding="utf-8")


class AddThreadsTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo = self.make_repo("svc")
        vault.register_project(self.root, "svc", [self.repo])

    def finish(self, **kw):
        kw.setdefault("harness", "claude")
        kw.setdefault("state_dir", self.state)
        summary = kw.pop("summary", "oturum")
        return vault.finish_session(self.root, str(self.repo), summary, **kw)

    def test_parallel_same_harness_sessions_keep_each_others_threads(self):
        a = self.finish(session_id="A", add_threads=["A işi"])
        b = self.finish(session_id="B", add_threads=["B işi"])
        self.assertEqual(len(a["added_threads"]), 1)
        self.assertEqual(len(b["added_threads"]), 1)
        self.assertEqual(b["closed_threads"], [])
        text = _threads(self.root)
        self.assertIn("A işi", text)
        self.assertIn("B işi", text)

        # A kendi isini kimlikle kapatir; B'nin isi acik kalir.
        c = self.finish(session_id="A2", close_threads=[f"t:{a['added_threads'][0]}"])
        self.assertEqual(c["closed_threads"], a["added_threads"])
        text = _threads(self.root)
        self.assertNotIn("A işi", text)
        self.assertIn("B işi", text)

    def test_merge_mode_open_threads_behaviour_unchanged(self):
        # Geriye uyum: open_threads (merge) hala kendi harness'inin listede olmayan maddesini kapatir.
        self.finish(session_id="A", open_threads=["A işi"])
        r = self.finish(session_id="B", open_threads=["B işi"])
        self.assertEqual(len(r["closed_threads"]), 1)
        self.assertNotIn("added_threads", r)
        text = _threads(self.root)
        self.assertNotIn("A işi", text)
        self.assertIn("B işi", text)

    def test_add_does_not_duplicate_existing_text_from_any_owner(self):
        self.finish(session_id="X", harness="codex", add_threads=["Ortak iş"])
        r = self.finish(session_id="Y", add_threads=["ortak  İŞ", "Yeni iş", "Yeni iş"])
        self.assertEqual(len(r["added_threads"]), 1)
        text = _threads(self.root)
        self.assertEqual(text.count("Ortak iş"), 1)
        self.assertEqual(text.count("Yeni iş"), 1)

    def test_add_and_close_in_same_call(self):
        a = self.finish(session_id="A", add_threads=["Eski iş"])
        r = self.finish(session_id="B", add_threads=["Yeni iş"], close_threads=[f"t:{a['added_threads'][0]}"])
        self.assertEqual(r["closed_threads"], a["added_threads"])
        self.assertNotEqual(r["added_threads"], a["added_threads"])
        text = _threads(self.root)
        self.assertNotIn("Eski iş", text)
        self.assertIn("Yeni iş", text)

    def test_session_card_and_receipt_list_added_threads(self):
        r = self.finish(session_id="A", add_threads=["Kartta görünmeli"])
        card = (self.root / "projects/svc/Son-Oturum.md").read_text(encoding="utf-8")
        receipt = (self.root / r["receipt"]).read_text(encoding="utf-8")
        self.assertIn("Kartta görünmeli", card)
        self.assertIn("Kartta görünmeli", receipt)

    def test_invalid_combinations_rejected_before_any_write(self):
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*.md"))
        with self.assertRaises(VaultError):
            self.finish(session_id="A", add_threads=["x"], open_threads=["y"])
        with self.assertRaises(VaultError):
            self.finish(session_id="A", add_threads=["x"], threads_mode="replace")
        after = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*.md"))
        self.assertEqual(before, after)

    def test_empty_add_list_is_noop_for_threads(self):
        self.finish(session_id="A", add_threads=["Kalsın"])
        r = self.finish(session_id="B", add_threads=[])
        self.assertEqual(r["added_threads"], [])
        self.assertEqual(r["closed_threads"], [])
        self.assertIn("Kalsın", _threads(self.root))

    def test_mcp_tool_exposes_add_threads(self):
        srv = McpServer(self.root, self.state, default_cwd=str(self.repo), default_harness="claude")
        schema = next(t for t in TOOLS if t["name"] == "memory_finish")["inputSchema"]
        self.assertIn("add_threads", schema["properties"])
        r1 = srv.call_tool("memory_finish", {"cwd": str(self.repo), "summary": "A",
                                             "add_threads": ["MCP A işi"], "session_id": "A"})
        r2 = srv.call_tool("memory_finish", {"cwd": str(self.repo), "summary": "B",
                                             "add_threads": ["MCP B işi"], "session_id": "B"})
        self.assertNotIn("isError", r1)
        self.assertNotIn("isError", r2)
        d2 = json.loads(r2["content"][0]["text"])
        self.assertEqual(d2["closed_threads"], [])
        text = _threads(self.root)
        self.assertIn("MCP A işi", text)
        self.assertIn("MCP B işi", text)
        bad = srv.call_tool("memory_finish", {"cwd": str(self.repo), "summary": "C",
                                              "add_threads": "tek metin", "session_id": "C"})
        self.assertTrue(bad.get("isError"))

    def test_cli_add_thread_flag(self):
        env_cmd = [sys.executable, str(MEM_PY), "finish", "--vault", str(self.root), "--project", "svc",
                   "--harness", "claude", "--json", "--summary", "cli"]
        r1 = subprocess.run(env_cmd + ["--session", "A", "--add-thread", "CLI A işi"],
                            capture_output=True, text=True, encoding="utf-8")
        r2 = subprocess.run(env_cmd + ["--session", "B", "--add-thread", "CLI B işi"],
                            capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["closed_threads"], [])
        text = _threads(self.root)
        self.assertIn("CLI A işi", text)
        self.assertIn("CLI B işi", text)
