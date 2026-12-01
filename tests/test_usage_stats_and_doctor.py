"""Faz 2.3: state_dir kullanim sayaci (doc_usage) ve doctor saglik ozeti testleri."""

from __future__ import annotations

import io
import json
import sqlite3
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path

from _helpers import IsolatedCase

from mem import cli, store, vault


class UsageStatsAndDoctorTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo = self.make_repo("svc")
        vault.register_project(self.root, "svc", [self.repo], name="Svc", state_dir=self.state)

    def _vault_files_snapshot(self) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        for p in self.root.rglob("*"):
            if p.is_file():
                st = p.stat()
                snap[str(p.relative_to(self.root))] = (st.st_mtime_ns, st.st_size)
        return snap

    def test_search_and_bootstrap_record_usage_outside_vault(self) -> None:
        d1 = vault.record_decision(
            self.root, "svc", "Redis TTL 300s", "Önbellek TTL 300 saniye olsun.",
            state_dir=self.state,
        )
        d2 = vault.record_decision(
            self.root, "svc", "PostgreSQL WAL", "Veritabanı WAL modu açık kalır.",
            state_dir=self.state,
        )
        before_vault = self._vault_files_snapshot()

        # search_memory: d1'i bulsun ve yalniz state_dir'deki doc_usage'a yazsin
        hits = vault.search_memory(self.root, "Redis TTL", project="svc", state_dir=self.state)
        self.assertTrue(any(h["doc_id"] == d1["path"] for h in hits))
        self.assertEqual(self._vault_files_snapshot(), before_vault)

        # bootstrap_context: task_hint ile d1'i ve cekirdek dosyalari saysin
        boot = vault.bootstrap_context(
            self.root, self.state, cwd=self.repo, task_hint="Redis TTL",
        )
        self.assertEqual(boot["status"], "ok")
        self.assertEqual(self._vault_files_snapshot(), before_vault)

        conn = store.connect(self.state)
        try:
            row_d1 = conn.execute(
                "SELECT search_hits, bootstrap_hits, last_search_at, last_bootstrap_at, last_hit_at "
                "FROM doc_usage WHERE doc_id = ?",
                (d1["path"],),
            ).fetchone()
            row_d2 = conn.execute(
                "SELECT * FROM doc_usage WHERE doc_id = ?", (d2["path"],),
            ).fetchone()
            row_core = conn.execute(
                "SELECT bootstrap_hits FROM doc_usage WHERE doc_id = 'Core.md'"
            ).fetchone()
        finally:
            conn.close()

        self.assertIsNotNone(row_d1)
        self.assertGreaterEqual(row_d1["search_hits"], 1)
        self.assertGreaterEqual(row_d1["bootstrap_hits"], 1)
        self.assertIsNotNone(row_d1["last_search_at"])
        self.assertIsNotNone(row_d1["last_bootstrap_at"])
        self.assertIsNone(row_d2)
        self.assertIsNotNone(row_core)
        self.assertEqual(row_core["bootstrap_hits"], 1)

    def test_usage_health_summary_30d_window_and_superseded_excluded(self) -> None:
        d_hit = vault.record_decision(
            self.root, "svc", "Önbellek Süresi", "Redis önbellek süresi 300 saniye olarak ayarlanır.",
            state_dir=self.state,
        )
        d_old = vault.record_decision(
            self.root, "svc", "Kuyruk Seçimi", "Arka plan işleri RabbitMQ üzerinden işlenir.",
            state_dir=self.state,
        )
        d_sup = vault.record_decision(
            self.root, "svc", "Log Biçimi", "Loglar düz metin biçiminde dosyaya yazılır.",
            state_dir=self.state,
        )
        vault.record_decision(
            self.root, "svc", "JSON Log Biçimi", "Loglar yapısal JSON biçiminde yazılır.",
            supersedes=[d_sup["path"]], state_dir=self.state,
        )

        now = datetime(2026, 12, 1, 12, 0, 0)
        conn = store.connect(self.state)
        try:
            store.record_usage(conn, [d_hit["path"]], "search", now=now - timedelta(days=5))
            store.record_usage(conn, [d_old["path"]], "search", now=now - timedelta(days=45))
        finally:
            conn.close()

        summary = vault.usage_health_summary(self.root, self.state, unused_days=30, now=now)
        self.assertEqual(summary["hit_within_window"], 1)
        # 3 aktif karar (d_hit, d_old, Yeni Karar C) - d_sup haric; d_hit dondu, 2 karar donmedi
        self.assertEqual(summary["unhit_decisions"], 2)
        self.assertGreater(summary["unhit_within_window"], 0)

    def test_stale_threads_uses_updated_at_not_created_at(self) -> None:
        vault.finish_session(
            self.root, self.repo, "İş açıldı.",
            add_threads=["Uzun süredir açık kalan iş"],
            session_id="s1", harness="claude", state_dir=self.state,
        )
        tpath = self.root / "projects/svc/Acik-Konular.md"
        txt = tpath.read_text(encoding="utf-8")

        # created_at 30 gun once ama updated_at bugun -> bayat OLMAMALI
        now = datetime(2026, 12, 1, 12, 0, 0)
        old_iso = (now - timedelta(days=30)).isoformat(timespec="seconds")
        fresh_iso = (now - timedelta(days=2)).isoformat(timespec="seconds")
        lines = []
        for ln in txt.splitlines():
            if ln.startswith("created_at:"):
                lines.append(f'created_at: "{old_iso}"')
            elif ln.startswith("updated_at:"):
                lines.append(f'updated_at: "{fresh_iso}"')
            else:
                lines.append(ln)
        tpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
        h_fresh = vault.usage_health_summary(self.root, self.state, stale_thread_days=14, now=now)
        self.assertEqual(h_fresh["stale_projects"], [])
        self.assertEqual(h_fresh["total_open_threads"], 1)

        # updated_at 20 gun once -> bayat OLMALI
        stale_iso = (now - timedelta(days=20)).isoformat(timespec="seconds")
        tpath.write_text(tpath.read_text(encoding="utf-8").replace(fresh_iso, stale_iso), encoding="utf-8")
        h_stale = vault.usage_health_summary(self.root, self.state, stale_thread_days=14, now=now)
        self.assertEqual(len(h_stale["stale_projects"]), 1)
        self.assertEqual(h_stale["stale_projects"][0]["project"], "svc")
        self.assertEqual(h_stale["stale_projects"][0]["open_count"], 1)
        self.assertEqual(h_stale["stale_projects"][0]["age_days"], 20)

    def test_v2_database_migrates_cleanly_to_v3(self) -> None:
        conn = store.connect(self.state)
        try:
            conn.execute("DROP TABLE doc_usage")
            conn.execute("PRAGMA user_version=2")
        finally:
            conn.close()

        conn2 = store.connect(self.state)
        try:
            ver = conn2.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(ver, store.SCHEMA_USER_VERSION)
            n = store.record_usage(conn2, ["Core.md"], "bootstrap")
            self.assertEqual(n, 1)
        finally:
            conn2.close()

    def test_doctor_reports_receipts_stale_threads_and_usage_counter(self) -> None:
        vault.record_decision(self.root, "svc", "Ornek Karar", "Karar metni.", state_dir=self.state)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["doctor", "--profile", "personal", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])
        by_name = {c["name"]: c for c in data["checks"]}
        self.assertIn("Makbuz yükü", by_name)
        self.assertIn("Bayat açık konular", by_name)
        self.assertIn("Kullanım sayacı (30 gün)", by_name)
        self.assertEqual(by_name["Kullanım sayacı (30 gün)"]["level"], "PASS")
        self.assertIn("silme gerekçesi değildir", by_name["Kullanım sayacı (30 gün)"]["detail"])

    def test_doctor_compactable_matches_compact_dry_run(self) -> None:
        r1 = vault.finish_session(self.root, self.repo, "Eski oturum 1.", session_id="old1", state_dir=self.state)
        r2 = vault.finish_session(self.root, self.repo, "Eski oturum 2.", session_id="old2", state_dir=self.state)
        old_iso = (datetime.now() - timedelta(days=20)).isoformat(timespec="seconds")
        fresh_iso = datetime.now().isoformat(timespec="seconds")
        for r in (r1, r2):
            p = self.root / r["receipt"]
            lines = []
            for ln in p.read_text(encoding="utf-8").splitlines():
                if ln.startswith("created_at:"):
                    lines.append(f'created_at: "{old_iso}"')
                elif ln.startswith("updated_at:"):
                    lines.append(f'updated_at: "{fresh_iso}"')
                else:
                    lines.append(ln)
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        vault.sync_index(self.root, self.state)

        dry = vault.compact_receipts(self.root, older_than_days=14, dry_run=True, state_dir=self.state)
        health = vault.usage_health_summary(self.root, self.state, compact_days=14)
        self.assertEqual(dry["compacted"], 2)
        self.assertEqual(health["compactable_receipts"], dry["compacted"])

    def test_bootstrap_budget_skipped_relevant_not_counted(self) -> None:
        d = vault.record_decision(
            self.root, "svc", "Redis TTL 300s", "Önbellek TTL 300 saniye olsun.",
            state_dir=self.state,
        )
        # Kucuk butcede ilgili notlar atlanir; gorunmeyen not sayaca yazilmamali
        boot = vault.bootstrap_context(
            self.root, self.state, cwd=self.repo, task_hint="Redis TTL", budget_chars=500,
        )
        self.assertIn("bütçe nedeniyle atlandı", boot["text"])
        self.assertNotIn(d["path"], boot["text"])

        conn = store.connect(self.state)
        try:
            row = conn.execute("SELECT * FROM doc_usage WHERE doc_id = ?", (d["path"],)).fetchone()
        finally:
            conn.close()
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
