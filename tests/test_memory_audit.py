"""PR #19: Salt-okuma hafiza dogruluk denetimi (mem audit / memory_audit)."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

from _helpers import IsolatedCase
from mem import cli, mcp_server, vault


class MemoryAuditTests(IsolatedCase):
    def _cli_json(self, *argv: str, expect: int = 0) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(list(argv))
        self.assertEqual(code, expect, f"CLI exit={code} for {argv}: {buf.getvalue()}")
        return json.loads(buf.getvalue())

    def test_broken_links_and_code_block_immunity(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("audit-links")
        vault.register_project(v, "audit-links", [str(repo)], state_dir=s)

        note_path = v / "projects" / "audit-links" / "baglanti-testi.md"
        note_path.write_text(
            "---\ntitle: Bağlantı Testi\nkind: note\nproject: audit-links\nstatus: active\n---\n\n"
            "# Bağlantı Testi\n\n"
            "Geçerli: [[Core]], [[Kurallar|Genel]], [Dış](https://example.com), [Bölüm](#baslik).\n"
            "Satır içi kod atlanır: `[[kod-ici-olmayan]]` ve `[kod](yok.md)`.\n"
            "```markdown\n"
            "[[kod-blogu-olmayan]]\n"
            "[blok](yok2.md)\n"
            "```\n"
            "Gerçek kırık wiki: [[olmayan-hedef-not]]\n"
            "Gerçek kırık md: [Eksik](olmayan-dosya.md)\n"
            "Kasa dışı kaçış: [Kaçış](../../../../disari.md)\n",
            encoding="utf-8",
        )

        res = vault.audit_memory(v, project="audit-links", state_dir=s)
        self.assertTrue(res["read_only"])
        targets = {(b["doc_id"], b["target"], b["link_type"]) for b in res["broken_links"]}
        self.assertEqual(targets, {
            ("projects/audit-links/baglanti-testi.md", "olmayan-hedef-not", "wikilink"),
            ("projects/audit-links/baglanti-testi.md", "olmayan-dosya.md", "markdown"),
            ("projects/audit-links/baglanti-testi.md", "../../../../disari.md", "markdown"),
        })

    def test_completion_evidence_exact_id_no_false_positive_and_date_order(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("audit-work")
        vault.register_project(v, "audit-work", [str(repo)], state_dir=s)

        # Open 5 threads:
        # 1. PR #42 -> later receipt says PR #42 merged -> MUST be flagged as stale_completed ("eskimiş")
        # 2. PR #43 -> same words ("inceleme bekliyor"), different ID -> MUST stay unverified
        # 3. No ID ("Önbellek tasarımı netleştirilecek") -> later receipt mentions same words completed -> MUST stay unverified
        # 4. TICKET-99 -> later receipt says "TICKET-99 henüz birleştirilmedi, bekliyor" (negated) -> MUST stay unverified
        # 5. JIRA-77 (dated 2026-12-05) -> older receipt (2026-11-01) says JIRA-77 completed -> MUST stay unverified
        vault.finish_session(
            v, "audit-work", "İlk oturum açılış özeti",
            add_threads=[
                "PR #42 inceleme bekliyor",
                "PR #43 inceleme bekliyor",
                "Önbellek tasarımı netleştirilecek",
                "TICKET-99 onayı bekliyor",
                "2026-12-05 JIRA-77 canlıya alınacak",
            ],
            session_id="s-open", harness="claude", state_dir=s,
        )

        # Older receipt (2026-11-01) mentioning JIRA-77 completed -> must NOT close the 2026-12-05 thread
        (v / "receipts" / "2026-11").mkdir(parents=True, exist_ok=True)
        (v / "receipts" / "2026-11" / "eski-jira.md").write_text(
            "---\ntitle: Eski Makbuz\nkind: receipt\nproject: audit-work\nstatus: active\n"
            "created_at: '2026-11-01T10:00:00'\nupdated_at: '2026-11-01T10:00:00'\n---\n\n"
            "# Makbuz\n\nJIRA-77 tamamlandı.\n",
            encoding="utf-8",
        )

        # Newer receipt: PR #42 merged; Önbellek tasarımı tamamlandı (no ID); TICKET-99 negated
        fin2 = vault.finish_session(
            v, "audit-work",
            "PR #42 squash ile birleştirildi. Önbellek tasarımı tamamlandı. TICKET-99 henüz birleştirilmedi, inceleme bekliyor.",
            session_id="s-done", harness="claude", state_dir=s,
        )

        res = vault.audit_memory(v, project="audit-work", state_dir=s)
        self.assertEqual(len(res["stale_completed"]), 1)
        st = res["stale_completed"][0]
        self.assertEqual(st["classification"], "eskimiş adayı")
        self.assertIn("PR #42", st["text"])
        self.assertEqual(st["matched_ids"], ["pr:42"])
        self.assertEqual(st["evidence_path"], fin2["receipt"])

        unv_texts = [u["text"] for u in res["unverified"]]
        self.assertEqual(len(unv_texts), 4)
        self.assertTrue(any("PR #43" in t for t in unv_texts))
        self.assertTrue(any("Önbellek tasarımı" in t for t in unv_texts))
        self.assertTrue(any("TICKET-99" in t for t in unv_texts))
        self.assertTrue(any("JIRA-77" in t for t in unv_texts))

    def test_read_only_scope_isolation_exclusions_cli_and_mcp(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("iso-a")
        repo_b = self.make_repo("iso-b")
        vault.register_project(v, "iso-a", [str(repo_a)], state_dir=s)
        vault.register_project(v, "iso-b", [str(repo_b)], state_dir=s)

        # Neighbor project has broken link + completed thread; archived/superseded/untrusted docs have broken links
        (v / "projects" / "iso-b" / "bozuk-b.md").write_text(
            "---\ntitle: B\nkind: note\nproject: iso-b\nstatus: active\n---\n\n[[b-olmayan]]\n", encoding="utf-8",
        )
        # Also remove iso-b/Kurallar.md so Kurallar.md pointer to iso-b is broken -> iso-a MUST NOT report it
        (v / "projects" / "iso-b" / "Kurallar.md").unlink()
        (v / "archive" / "2026-12.md").write_text(
            "---\ntitle: Arşiv\nkind: note\nstatus: archived\n---\n\n[[arsiv-olmayan]]\n", encoding="utf-8",
        )
        (v / "projects" / "iso-a" / "guvensiz.md").write_text(
            "---\ntitle: Güvensiz\nkind: note\nproject: iso-a\nstatus: active\ntrust: untrusted\n---\n\n[[guvensiz-olmayan]]\n",
            encoding="utf-8",
        )
        (v / "projects" / "iso-a" / "eski-karar.md").write_text(
            "---\ntitle: Eski\nkind: decision\nproject: iso-a\nstatus: superseded\n---\n\n[[sup-olmayan]]\n",
            encoding="utf-8",
        )

        # Snapshot all vault files before audit
        before_files = {
            p.relative_to(v).as_posix(): p.read_bytes()
            for p in v.rglob("*") if p.is_file()
        }

        # CLI & MCP in iso-a scope: 0 broken links (no leak from iso-b, archive, untrusted, superseded)
        cli_res = self._cli_json("audit", "--profile", "personal", "--cwd", str(repo_a), "--json")
        self.assertEqual(cli_res["broken_links"], [])
        self.assertTrue(cli_res["read_only"])

        srv = mcp_server.McpServer(v, state_dir=s, default_cwd=str(repo_a))
        mcp_resp = srv.call_tool("memory_audit", {"cwd": str(repo_a)})
        self.assertFalse(mcp_resp.get("isError", False))
        mcp_res = json.loads(mcp_resp["content"][0]["text"])
        self.assertEqual(mcp_res["broken_links"], [])

        # Vault files MUST be byte-identical after audit
        after_files = {
            p.relative_to(v).as_posix(): p.read_bytes()
            for p in v.rglob("*") if p.is_file()
        }
        self.assertEqual(before_files, after_files)

    def test_frontmatter_line_numbers_clause_guards_and_markdown_relative_url_decode(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("audit-edge")
        vault.register_project(v, "audit-edge", [str(repo)], state_dir=s)

        # Existing file with Turkish char + space in project folder
        (v / "projects" / "audit-edge" / "İki renk.md").write_text(
            "---\ntitle: İki renk\nkind: note\nproject: audit-edge\nstatus: active\n---\n\nİçerik.\n",
            encoding="utf-8",
        )
        # Note with 6-line frontmatter:
        # L1: ---  L2: title  L3: kind  L4: project  L5: status  L6: ---  L7: blank
        # L8: valid URL-encoded link to "İki renk.md"
        # L9: broken relative markdown link to "Core.md" (Core.md is at vault root, not projects/audit-edge/)
        # L10: broken wikilink
        edge_note = v / "projects" / "audit-edge" / "satir-ve-baglanti.md"
        edge_note.write_text(
            "---\n"
            "title: Satır Testi\n"
            "kind: note\n"
            "project: audit-edge\n"
            "status: active\n"
            "---\n"
            "\n"
            "Geçerli URL kodlamalı: [İki renk](%C4%B0ki%20renk.md)\n"
            "Göreli eksik: [Kök](Core.md)\n"
            "Kırık wiki: [[yok-wiki]]\n",
            encoding="utf-8",
        )

        # Older receipt (2026-11-01) mentioning PR #7206 merged BEFORE hand-added thread
        (v / "receipts" / "2026-11").mkdir(parents=True, exist_ok=True)
        (v / "receipts" / "2026-11" / "eski-7206.md").write_text(
            "---\ntitle: Eski\nkind: receipt\nproject: audit-edge\nstatus: active\n"
            "created_at: '2026-11-01T10:00:00'\nupdated_at: '2026-11-01T10:00:00'\n---\n\n"
            "# Makbuz\n\nPR #7206 birleştirildi.\n",
            encoding="utf-8",
        )

        # Open 5 threads (L10..L14): first 4 with explicit timestamps so open time is known, 5th hand-added without date
        t_path = v / "projects" / "audit-edge" / "Acik-Konular.md"
        t_path.write_text(
            "---\n"
            "title: audit-edge açık konular\n"
            "kind: threads\n"
            "project: audit-edge\n"
            "status: active\n"
            "---\n"
            "\n"
            "# audit-edge — Açık Konular\n"
            "\n"
            "- [ ] 2026-11-30 10:00 PR #7201 inceleme bekliyor\n"
            "- [ ] 2026-11-30 10:00 PR #7203 birleştirme bekliyor\n"
            "- [ ] 2026-11-30 10:00 PR #7204 birleştirme bekliyor\n"
            "- [ ] 2026-11-30 10:00 PR #7205 inceleme bekliyor\n"
            "- [ ] PR #7206 elle eklendi\n",
            encoding="utf-8",
        )

        # Newer receipt with question, sub-part completion, and multi-ID comma sentence
        vault.finish_session(
            v, "audit-edge",
            "PR #7201 tamamlandı mı? PR #7203 testleri tamamlandı. PR #7204 birleştirildi, PR #7205 incelemede.",
            session_id="s-guards", harness="claude", state_dir=s,
        )

        res = vault.audit_memory(v, project="audit-edge", state_dir=s)

        # (1) & (3) Broken links: exact 1-based file line numbers (L9, L10), URL-encoded "İki renk.md" is NOT broken
        bl = {(b["doc_id"], b["line"], b["target"]) for b in res["broken_links"]}
        self.assertEqual(bl, {
            ("projects/audit-edge/satir-ve-baglanti.md", 9, "Core.md"),
            ("projects/audit-edge/satir-ve-baglanti.md", 10, "yok-wiki"),
        })

        # (1) & (2) ONLY PR #7204 (at exact file line 12) is stale_completed; #7201, #7203, #7205, #7206 stay unverified
        self.assertEqual(len(res["stale_completed"]), 1)
        st = res["stale_completed"][0]
        self.assertEqual(st["classification"], "eskimiş adayı")
        self.assertEqual(st["matched_ids"], ["pr:7204"])
        self.assertEqual(st["line"], 12)
        unv_by_line = {u["line"]: u["text"] for u in res["unverified"]}
        self.assertEqual(set(unv_by_line.keys()), {10, 11, 13, 14})

        # (4) Code block in an active receipt ("PR #7524 birleştirildi"), date-only same-day thread,
        # 16:00 open vs 09:00 same-day receipt, and PR mentioned only as source ("PR #7527'den doğan kural" /
        # "Rehber hazırla (PR #7528)") must NOT produce false positives.
        # Also verify broken_link_groups groups same wiki target with different aliases into 1 group,
        # and separates same relative markdown text in 2 different folders into 2 distinct resolved targets.
        (v / "projects" / "audit-edge" / "ikinci-kirik.md").write_text(
            "---\ntitle: İkinci Kırık\nkind: note\nproject: audit-edge\nstatus: active\n---\n\n"
            "[[yok-wiki|Başka Görünen Ad]]\n[Alt eksik](eksik.md)\n",
            encoding="utf-8",
        )
        (v / "projects" / "audit-edge" / "kararlar" / "ucuncu-kirik.md").write_text(
            "---\ntitle: Üçüncü Kırık\nkind: decision\nproject: audit-edge\nstatus: active\n---\n\n"
            "[Karar eksik](eksik.md)\n",
            encoding="utf-8",
        )
        t_path.write_text(
            t_path.read_text(encoding="utf-8")
            + "- [ ] 2026-11-30 10:00 PR #7524 birleştirme bekliyor\n"
            + "- [ ] 2026-12-01 PR #7525 birleştirme bekliyor\n"
            + "- [ ] 2026-12-01 16:00 PR #7526 birleştirme bekliyor\n"
            + "- [ ] 2026-11-30 10:00 PR #7527'den doğan kuralı rehbere ekle\n"
            + "- [ ] 2026-11-30 10:00 Yeni kullanım rehberi hazırla (PR #7528)\n"
            + "- [ ] 2026-11-30 10:00 PR #7529 kaynak alınarak yeni rehber hazırlanacak\n",
            encoding="utf-8",
        )
        (v / "receipts" / "2026-12").mkdir(parents=True, exist_ok=True)
        (v / "receipts" / "2026-12" / "kod-ve-ayni-gun.md").write_text(
            "---\ntitle: Kod ve Aynı Gün\nkind: receipt\nproject: audit-edge\nstatus: active\n"
            "created_at: '2026-12-01T09:00:00'\nupdated_at: '2026-12-01T09:00:00'\n---\n\n"
            "# Makbuz\n\nPR #7525 birleştirildi. PR #7526 birleştirildi. PR #7527 birleştirildi. PR #7528 birleştirildi. PR #7529 birleştirildi.\n\n"
            "```text\nPR #7524 birleştirildi.\n```\n",
            encoding="utf-8",
        )
        res2 = vault.audit_memory(v, project="audit-edge", state_dir=s)
        stale_ids = {cid for item in res2["stale_completed"] for cid in item["matched_ids"]}
        self.assertNotIn("pr:7524", stale_ids)
        self.assertNotIn("pr:7525", stale_ids)
        self.assertNotIn("pr:7526", stale_ids)
        self.assertNotIn("pr:7527", stale_ids)
        self.assertNotIn("pr:7528", stale_ids)
        self.assertNotIn("pr:7529", stale_ids)
        grp_map = {g["target"]: g["count"] for g in res2["broken_link_groups"]}
        # Same wiki target with different alias grouped together (count=2)
        self.assertEqual(grp_map["yok-wiki"], 2)
        # Same relative markdown text "eksik.md" in 2 different folders -> 2 separate resolved groups (1 each)
        self.assertEqual(grp_map["projects/audit-edge/eksik.md"], 1)
        self.assertEqual(grp_map["projects/audit-edge/kararlar/eksik.md"], 1)


if __name__ == "__main__":
    unittest.main()
