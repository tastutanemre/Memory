"""PR-A: Ayarlanabilir bootstrap bütçesi (öncelik sırası + doctor) ve read_hits telemetrisi."""

from __future__ import annotations

import contextlib
from datetime import datetime
import io
import json
import sqlite3
import unittest

from _helpers import IsolatedCase
from mem import cli, config, mcp_server, store, vault


class BudgetAndReadHitsTests(IsolatedCase):
    def _cli_json(self, *argv: str, expect: int = 0) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(list(argv))
        self.assertEqual(code, expect, f"CLI exit={code} for {argv}: {buf.getvalue()}")
        return json.loads(buf.getvalue())
    def test_budget_precedence_and_validation(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("svc-a")
        repo_b = self.make_repo("svc-b")
        vault.register_project(v, "svc-a", [str(repo_a)], name="Svc A", state_dir=s, budget_chars=18000)
        vault.register_project(v, "svc-b", [str(repo_b)], name="Svc B", state_dir=s)

        # 1. Default 12000 when neither vault nor project sets budget
        self.assertEqual(config.resolve_bootstrap_budget(v, project=None), 12000)
        self.assertEqual(config.resolve_bootstrap_budget(v, project="svc-b"), 12000)
        # 2. Project overrides default
        self.assertEqual(config.resolve_bootstrap_budget(v, project="svc-a"), 18000)
        # 3. Call override beats project
        self.assertEqual(config.resolve_bootstrap_budget(v, project="svc-a", override=9500), 9500)

        # 4. Vault budget overrides default (12000), project still beats vault, override beats project
        meta_path = config.vault_meta_path(v)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["bootstrap_budget_chars"] = 15000
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        self.assertEqual(config.resolve_bootstrap_budget(v, project=None), 15000)
        self.assertEqual(config.resolve_bootstrap_budget(v, project="svc-b"), 15000)
        self.assertEqual(config.resolve_bootstrap_budget(v, project="svc-a"), 18000)
        self.assertEqual(config.resolve_bootstrap_budget(v, project="svc-a", override=7000), 7000)

        # 5. bootstrap_context returns resolved budget_chars
        res_a = vault.bootstrap_context(v, s, project="svc-a")
        self.assertEqual(res_a["budget_chars"], 18000)
        res_b = vault.bootstrap_context(v, s, project="svc-b")
        self.assertEqual(res_b["budget_chars"], 15000)
        res_ov = vault.bootstrap_context(v, s, project="svc-a", budget_chars=6500)
        self.assertEqual(res_ov["budget_chars"], 6500)

        # 6. Invalid budgets rejected (bool, out of range, string)
        for bad in (True, False, 0, 499, 50001, "12000"):
            with self.assertRaises(ValueError):
                config.validate_budget_chars(bad)
        with self.assertRaises(ValueError):
            vault.register_project(v, "svc-b", [str(repo_b)], state_dir=s, budget_chars=100)

    def test_mcp_and_cli_use_configured_budget(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("alpha-repo")
        added = self._cli_json(
            "project", "add", "alpha-repo", "--root", str(repo), "--budget", "16000", "--profile", "personal", "--json"
        )
        self.assertEqual(added["bootstrap_budget_chars"], 16000)

        # CLI bootstrap without --budget uses project budget (16000)
        boot_cli = self._cli_json("bootstrap", "--profile", "personal", "--cwd", str(repo), "--json")
        self.assertEqual(boot_cli["budget_chars"], 16000)

        # MCP memory_bootstrap without budget_chars uses project budget (no 8000 fallback)
        # Add 9500-char project rule: would warn of overflow under 8000, must NOT warn under 16000
        vault.add_rule(v, "alpha-repo", "Uzun kural " + ("k" * 9500), state_dir=s)
        srv = mcp_server.McpServer(v, state_dir=s, default_cwd=str(repo))
        resp = srv.call_tool("memory_bootstrap", {"cwd": str(repo)})
        self.assertFalse(resp.get("isError", False))
        text = resp["content"][0]["text"]
        self.assertNotIn("Bütçe uyarısı", text)

        # MCP rejects bool or out-of-range budget_chars
        resp_bool = srv.call_tool("memory_bootstrap", {"cwd": str(repo), "budget_chars": True})
        self.assertTrue(resp_bool.get("isError"))
        resp_zero = srv.call_tool("memory_bootstrap", {"cwd": str(repo), "budget_chars": 0})
        self.assertTrue(resp_zero.get("isError"))

    def test_doctor_evaluates_per_scope_configured_budget(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("big-proj")
        repo_b = self.make_repo("small-proj")
        vault.register_project(v, "big-proj", [str(repo_a)], name="Big Proj", state_dir=s)
        vault.register_project(v, "small-proj", [str(repo_b)], name="Small Proj", state_dir=s)

        # ~9500 chars mandatory rules for big-proj: >= 75% of default 12000 -> WARN
        vault.add_rule(v, "big-proj", "Uzun proje kuralı " + ("x" * 9300), state_dir=s)
        doc1 = self._cli_json("doctor", "--profile", "personal", "--json")
        chk1 = [c for c in doc1["checks"] if c["name"] == "Bootstrap kural bütçesi"][0]
        self.assertEqual(chk1["level"], "WARN")
        self.assertIn("big-proj", chk1["detail"])
        self.assertIn("/ 12000", chk1["detail"])

        # Raising big-proj budget to 16000 -> ~9500 / 16000 (~59% < 75%) -> PASS
        vault.register_project(v, "big-proj", [str(repo_a)], name="Big Proj", state_dir=s, budget_chars=16000)
        doc2 = self._cli_json("doctor", "--profile", "personal", "--json")
        chk2 = [c for c in doc2["checks"] if c["name"] == "Bootstrap kural bütçesi"][0]
        self.assertEqual(chk2["level"], "PASS")
        self.assertIn("/ 16000", chk2["detail"])

        # Lowering big-proj budget to 8000 -> overflow (>8000) -> WARN
        vault.register_project(v, "big-proj", [str(repo_a)], name="Big Proj", state_dir=s, budget_chars=8000)
        doc3 = self._cli_json("doctor", "--profile", "personal", "--json")
        chk3 = [c for c in doc3["checks"] if c["name"] == "Bootstrap kural bütçesi"][0]
        self.assertEqual(chk3["level"], "WARN")
        self.assertIn(">8000", chk3["detail"])

        # Corrupt vault budget setting does not crash doctor or hide project overflow; emits separate WARN with scope
        meta_path = config.vault_meta_path(v)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["bootstrap_budget_chars"] = 50
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        # Also corrupt small-proj budget in projects.json; big-proj overflow (>8000) must STILL be reported
        projs = config.load_projects(v)
        for p in projs:
            if p["slug"] == "small-proj":
                p["bootstrap_budget_chars"] = 10
        config.save_projects(v, projs)
        doc4 = self._cli_json("doctor", "--profile", "personal", "--json")
        cfg_chk = [c for c in doc4["checks"] if c["name"] == "Bootstrap bütçe ayarı"][0]
        self.assertEqual(cfg_chk["level"], "WARN")
        self.assertIn("genel", cfg_chk["detail"])
        self.assertIn("small-proj", cfg_chk["detail"])
        chk4 = [c for c in doc4["checks"] if c["name"] == "Bootstrap kural bütçesi"][0]
        self.assertEqual(chk4["level"], "WARN")
        self.assertIn("big-proj", chk4["detail"])
        self.assertIn(">8000", chk4["detail"])

    def test_doctor_exact_threshold_and_unrounded_peak_ratio(self):
        v, s = self.make_vault("personal")
        repo_s = self.make_repo("edge-small")
        repo_l = self.make_repo("edge-large")
        vault.register_project(v, "edge-small", [str(repo_s)], name="Edge Small", state_dir=s, budget_chars=1001)
        vault.register_project(v, "edge-large", [str(repo_l)], name="Edge Large", state_dir=s, budget_chars=20000)

        # Strip Core.md and Kurallar.md bodies to empty so project Kurallar.md controls exact mandatory length
        (v / "Core.md").write_text("---\ntitle: Core\nkind: knowledge\nstatus: active\n---\n\n", encoding="utf-8")
        (v / "Kurallar.md").write_text("---\ntitle: Genel\nkind: rule\nstatus: active\n---\n\n", encoding="utf-8")

        def _set_exact_mandatory_len(slug: str, name: str, target_len: int) -> None:
            header = f"# Hafıza bağlamı — {name} ({slug})\n\n## Proje kuralları ({slug})\n\n"
            pad = target_len - len(header)
            self.assertGreater(pad, 0)
            (v / "projects" / slug / "Kurallar.md").write_text(
                f"---\ntitle: {name}\nkind: rule\nstatus: active\n---\n\n" + ("a" * pad),
                encoding="utf-8",
            )

        # 750 / 1001 = 74.93% < 75% -> PASS; 14990 / 20000 = 74.95% < 75% -> PASS
        _set_exact_mandatory_len("edge-small", "Edge Small", 750)
        _set_exact_mandatory_len("edge-large", "Edge Large", 14990)
        doc_pass = self._cli_json("doctor", "--profile", "personal", "--json")
        chk_pass = [c for c in doc_pass["checks"] if c["name"] == "Bootstrap kural bütçesi"][0]
        self.assertEqual(chk_pass["level"], "PASS")
        self.assertIn("14990 kr (%75 / 20000)", chk_pass["detail"])

        # 751 / 1001 = 75.02% >= 75% -> WARN and MUST be reported as peak over 14990/20000 (74.95%)
        _set_exact_mandatory_len("edge-small", "Edge Small", 751)
        doc_warn = self._cli_json("doctor", "--profile", "personal", "--json")
        chk_warn = [c for c in doc_warn["checks"] if c["name"] == "Bootstrap kural bütçesi"][0]
        self.assertEqual(chk_warn["level"], "WARN")
        self.assertIn("en yüksek=751 kr (%75 / 1001)", chk_warn["detail"])
        self.assertIn("edge-small", chk_warn["detail"])
        self.assertNotIn("edge-large", chk_warn["detail"])

    def _read_hits(self, state_dir, doc_id: str) -> tuple[int, str | None, str | None] | None:
        conn = store.connect(state_dir)
        try:
            row = conn.execute(
                "SELECT read_hits, last_read_at, last_hit_at FROM doc_usage WHERE doc_id = ?",
                (doc_id,),
            ).fetchone()
            return (row["read_hits"], row["last_read_at"], row["last_hit_at"]) if row else None
        finally:
            conn.close()

    def test_read_hits_full_partial_archive_and_denied(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("proj-a")
        repo_b = self.make_repo("proj-b")
        vault.register_project(v, "proj-a", [str(repo_a)], state_dir=s)
        vault.register_project(v, "proj-b", [str(repo_b)], state_dir=s)

        dec_a = vault.record_decision(
            v, "proj-a", "Önbellek Kararı", "Redis kullanılacak",
            context="Yüksek okuma yükü", rationale="Düşük gecikme", state_dir=s,
        )
        dec_b = vault.record_decision(
            v, "proj-b", "Gizli Karar", "Başka proje kararı", state_dir=s,
        )
        doc_a = dec_a["path"]
        doc_b = dec_b["path"]

        # Create a project-scoped archive section via rule removal
        vault.add_rule(v, "proj-a", "Geçici deneme kuralı", reason="test", state_dir=s)
        vault.add_rule(v, "proj-a", "Geçici deneme kuralı", remove=True, state_dir=s)
        arch_file = next((v / "archive").glob("*.md"))
        arch_path = arch_file.relative_to(v).as_posix()

        # 1. Full read increments read_hits -> 1
        vault.read_note(v, doc_a, project="proj-a", state_dir=s)
        h1 = self._read_hits(s, doc_a)
        self.assertIsNotNone(h1)
        self.assertEqual(h1[0], 1)
        self.assertIsNotNone(h1[1])
        self.assertIsNotNone(h1[2])

        # 2. Partial heading read increments read_hits -> 2
        res_h = vault.read_note(v, doc_a, project="proj-a", state_dir=s, heading="Önbellek Kararı")
        self.assertTrue(res_h["partial"])
        self.assertEqual(self._read_hits(s, doc_a)[0], 2)

        # 3. Partial line-range read increments read_hits -> 3
        res_l = vault.read_note(v, doc_a, project="proj-a", state_dir=s, start_line=1, end_line=5)
        self.assertTrue(res_l["partial"])
        self.assertEqual(self._read_hits(s, doc_a)[0], 3)

        # 4. Project-scoped archive section read increments read_hits on archive doc
        arch_hits = vault.search_memory(v, "Geçici deneme", project="proj-a", include_archived=True, state_dir=s)
        arch_hit = [h for h in arch_hits if h["doc_id"] == arch_path][0]
        res_arch = vault.read_note(v, arch_path, project="proj-a", state_dir=s, heading=arch_hit["heading_path"])
        self.assertTrue(res_arch["partial"])
        self.assertEqual(self._read_hits(s, arch_path)[0], 1)

        # 5. Denied & failed reads must NOT increment read_hits
        with self.assertRaises(vault.VaultError):
            vault.read_note(v, doc_b, project="proj-a", state_dir=s)
        self.assertIsNone(self._read_hits(s, doc_b))

        with self.assertRaises(vault.VaultError):
            vault.read_note(v, arch_path, project="proj-a", state_dir=s)
        self.assertEqual(self._read_hits(s, arch_path)[0], 1)

        with self.assertRaises(vault.VaultError):
            vault.read_note(v, "projects/proj-a/yok.md", project="proj-a", state_dir=s)
        self.assertIsNone(self._read_hits(s, "projects/proj-a/yok.md"))

        with self.assertRaises(vault.VaultError):
            vault.read_note(v, doc_a, project="proj-a", state_dir=s, heading="Olmayan Başlık")
        self.assertEqual(self._read_hits(s, doc_a)[0], 3)

        with self.assertRaises(ValueError):
            vault.read_note(v, doc_a, project="proj-a", state_dir=s, start_line=10, end_line=2)
        self.assertEqual(self._read_hits(s, doc_a)[0], 3)

    def test_v3_to_v4_migration_preserves_usage_rows(self):
        v3_dir = self.tmp / "v3_state"
        v3_dir.mkdir(parents=True, exist_ok=True)
        db_file = v3_dir / "index.sqlite3"
        # Build a synthetic v3 database without read_hits / last_read_at
        raw = sqlite3.connect(str(db_file))
        raw.executescript(
            """
            CREATE TABLE documents (
                doc_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                note_type TEXT NOT NULL,
                project TEXT,
                status TEXT NOT NULL,
                trust TEXT NOT NULL,
                tags TEXT NOT NULL,
                updated TEXT,
                sha256 TEXT NOT NULL,
                mtime_ns INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL,
                summary TEXT NOT NULL
            );
            CREATE TABLE passages (
                passage_id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT NOT NULL,
                heading_path TEXT NOT NULL,
                project TEXT,
                body TEXT NOT NULL
            );
            CREATE TABLE doc_usage (
                doc_id TEXT PRIMARY KEY,
                search_hits INTEGER NOT NULL DEFAULT 0,
                bootstrap_hits INTEGER NOT NULL DEFAULT 0,
                last_search_at TEXT,
                last_bootstrap_at TEXT,
                last_hit_at TEXT NOT NULL
            );
            INSERT INTO doc_usage(doc_id, search_hits, bootstrap_hits, last_search_at, last_hit_at)
            VALUES ('projects/demo/kararlar/eski.md', 4, 2, '2026-11-01T10:00:00', '2026-11-01T10:00:00');
            PRAGMA user_version = 3;
            """
        )
        raw.commit()
        raw.close()

        conn = store.connect(v3_dir)
        try:
            ver = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(ver, store.SCHEMA_USER_VERSION)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(doc_usage)")}
            self.assertIn("read_hits", cols)
            self.assertIn("last_read_at", cols)

            row = conn.execute(
                "SELECT * FROM doc_usage WHERE doc_id = 'projects/demo/kararlar/eski.md'"
            ).fetchone()
            self.assertEqual(row["search_hits"], 4)
            self.assertEqual(row["bootstrap_hits"], 2)
            self.assertEqual(row["read_hits"], 0)
            self.assertIsNone(row["last_read_at"])

            store.record_usage(
                conn,
                ["projects/demo/kararlar/eski.md"],
                source="read",
                now=datetime(2026, 12, 1, 12, 0, 0),
            )
            row2 = conn.execute(
                "SELECT * FROM doc_usage WHERE doc_id = 'projects/demo/kararlar/eski.md'"
            ).fetchone()
            self.assertEqual(row2["search_hits"], 4)
            self.assertEqual(row2["read_hits"], 1)
            self.assertEqual(row2["last_read_at"], "2026-12-01T12:00:00")
            self.assertEqual(row2["last_hit_at"], "2026-12-01T12:00:00")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
