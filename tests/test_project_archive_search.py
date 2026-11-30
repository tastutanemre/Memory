"""Proje kapsamli arsiv aramasi: arsivde yalniz o projenin isaretli bolumleri gorunur."""

from __future__ import annotations

import sqlite3
import unittest

from _helpers import IsolatedCase

from mem import store, vault
from mem.frontmatter import parse_markdown

ARCHIVE = """---
title: Arşiv 2026-01
kind: note
status: archived
---
# Arşiv 2026-01

<!-- proje: alpha -->
## 2026-01-05 10:00 · Oturum · s1
Alpha tarafında kuantum önbellek denemesi yapıldı.

<!-- proje: beta -->
## 2026-01-06 11:00 · Oturum · s2
Beta tarafında kuantum sırrı denendi.

<!-- proje: alpha · kapanan-konular -->
## 2026-01-07 09:00 · Kapanan Konular · s3

- [x] Zeplin entegrasyonu bitti *(açan: claude, kapatan: codex, t:abc123)*

<!-- kurallar: projects/beta/Kurallar.md -->
- ~~Beta için pelikan kuralı~~ *(kaldırıldı: eski)*

<!-- kurallar: Kurallar.md -->
- ~~Genel pelikan kuralı~~ *(kaldırıldı: eski)*
"""


class ProjectArchiveSearchTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        vault.register_project(self.root, "alpha", [self.make_repo("alpha")], name="Alpha")
        vault.register_project(self.root, "beta", [self.make_repo("beta")], name="Beta")
        self.write_md(self.root, "archive/2026-01.md", ARCHIVE)

    def search(self, q, **kw):
        return vault.search_memory(self.root, q, state_dir=self.state, **kw)

    def test_archive_passages_are_attributed_by_marker(self):
        _meta, body = parse_markdown(ARCHIVE)
        got = [(proj, text) for _h, text, proj in store.archive_passages(body, "Arşiv 2026-01")]
        by_proj = {}
        for proj, text in got:
            by_proj.setdefault(proj, []).append(text)
        self.assertTrue(any("Alpha tarafında" in t for t in by_proj["alpha"]))
        self.assertTrue(any("Zeplin" in t for t in by_proj["alpha"]))
        self.assertTrue(any("Beta tarafında" in t for t in by_proj["beta"]))
        self.assertTrue(any("Beta için pelikan" in t for t in by_proj["beta"]))
        self.assertTrue(any("Genel pelikan" in t for t in by_proj[None]))
        # isaret satirlari pasaj metnine girmez
        self.assertFalse(any("<!--" in t for _p, t in got))

    def test_own_archive_cards_visible_in_project_scope(self):
        res = self.search("kuantum", project="alpha", include_archived=True)
        hit = next(r for r in res if r["doc_id"] == "archive/2026-01.md")
        self.assertIn("Alpha", hit["snippet"])
        self.assertNotIn("Beta", hit["snippet"])
        self.assertEqual(hit["project"], "alpha")
        res = self.search("zeplin entegrasyonu", project="alpha", include_archived=True)
        self.assertIn("archive/2026-01.md", [r["doc_id"] for r in res])

    def test_other_project_and_global_archive_hidden_in_project_scope(self):
        ids = [r["doc_id"] for r in self.search("zeplin", project="beta", include_archived=True)]
        self.assertNotIn("archive/2026-01.md", ids)
        # genel (projesiz) arsiv bolumu proje kapsaminda gelmez
        res = self.search("genel pelikan", project="alpha", include_archived=True)
        self.assertNotIn("archive/2026-01.md", [r["doc_id"] for r in res])
        res = self.search("pelikan", project="beta", include_archived=True)
        hit = next(r for r in res if r["doc_id"] == "archive/2026-01.md")
        self.assertIn("Beta için", hit["snippet"])

    def test_archive_still_hidden_without_flag_and_visible_in_vault_scope(self):
        self.assertNotIn("archive/2026-01.md",
                         [r["doc_id"] for r in self.search("kuantum", project="alpha")])
        self.assertNotIn("archive/2026-01.md", [r["doc_id"] for r in self.search("kuantum")])
        self.assertIn("archive/2026-01.md",
                      [r["doc_id"] for r in self.search("genel pelikan", include_archived=True)])

    def test_project_archive_read_still_refused(self):
        with self.assertRaises(vault.VaultError):
            vault.read_note(self.root, "archive/2026-01.md", project="alpha")

    def test_compacted_receipts_visible_in_own_project_scope_only(self):
        self.write_md(self.root, "receipts/2026-01/alpha-eski.md",
                      "---\ntitle: Eski\nkind: receipt\nproject: alpha\nstatus: archived\n---\n# Eski\n\nalbatros göçü\n")
        self.assertIn("receipts/2026-01/alpha-eski.md",
                      [r["doc_id"] for r in self.search("albatros", project="alpha", include_archived=True)])
        self.assertNotIn("receipts/2026-01/alpha-eski.md",
                         [r["doc_id"] for r in self.search("albatros", project="beta", include_archived=True)])
        self.assertNotIn("receipts/2026-01/alpha-eski.md",
                         [r["doc_id"] for r in self.search("albatros", project="alpha")])


class SchemaMigrationTests(IsolatedCase):
    def test_v1_index_gets_passage_project_and_archive_reindexed(self):
        root, state = self.make_vault("personal")
        vault.register_project(root, "alpha", [self.make_repo("alpha")], name="Alpha")
        self.write_md(root, "archive/2026-01.md", ARCHIVE)
        vault.search_memory(root, "kuantum", state_dir=state)  # v2 indeks olustur
        # v1 indeksini taklit et: proje sutunsuz passages + user_version=1
        db = state / "index.sqlite3"
        con = sqlite3.connect(str(db))
        con.executescript(
            "DROP TRIGGER passages_ai; DROP TRIGGER passages_ad;"
            "ALTER TABLE passages DROP COLUMN project;"
            "PRAGMA user_version=1;"
        )
        con.close()
        res = vault.search_memory(root, "kuantum", project="alpha", include_archived=True, state_dir=state)
        hit = next(r for r in res if r["doc_id"] == "archive/2026-01.md")
        self.assertEqual(hit["project"], "alpha")
        con = sqlite3.connect(str(db))
        try:
            self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], store.SCHEMA_USER_VERSION)
            cols = {r[1] for r in con.execute("PRAGMA table_info(passages)")}
            self.assertIn("project", cols)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
