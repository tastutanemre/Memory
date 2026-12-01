"""Bolum (heading) ve satir araligi (start_line/end_line) okuma + proje kapsamli arsiv bolumu + arama sha256 testleri."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout

from _helpers import IsolatedCase

from mem import cli, vault
from mem.mcp_server import McpServer
from mem.vault import VaultError


class ReadSectionAndLinesTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo_a = self.make_repo("alpha")
        self.repo_b = self.make_repo("beta")
        vault.register_project(self.root, "alpha", [self.repo_a], name="Alpha", state_dir=self.state)
        vault.register_project(self.root, "beta", [self.repo_b], name="Beta", state_dir=self.state)

    def _write_multi_section_note(self) -> str:
        rel = "projects/alpha/Mimari.md"
        (self.root / rel).write_text(
            "---\n"
            "title: Alpha Mimarisi\n"
            "kind: note\n"
            "project: alpha\n"
            "status: active\n"
            "---\n"
            "# Alpha Mimarisi\n\n"
            "## Önbellek\n\n"
            "Ana önbellek katmanı Redis kullanır.\n\n"
            "### TTL Politikası\n\n"
            "Varsayılan TTL 300 saniyedir.\n\n"
            "```markdown\n"
            "## Kod İçi Sahte Başlık\n"
            "Bu satır başlık sayılmamalı.\n"
            "```\n\n"
            "## Kuyruk\n\n"
            "Arka plan işleri kuyruktan yürür.\n",
            encoding="utf-8",
        )
        vault.sync_index(self.root, self.state)
        return rel

    def test_search_returns_sha256_and_read_heading_includes_subheadings_and_ignores_fences(self) -> None:
        rel = self._write_multi_section_note()
        hits = vault.search_memory(self.root, "Varsayılan TTL 300", project="alpha", state_dir=self.state)
        hit = next(h for h in hits if h["doc_id"] == rel)
        self.assertTrue(hit.get("sha256"))
        self.assertEqual(hit["heading_path"], "Alpha Mimarisi > Önbellek > TTL Politikası")

        # Arama sonucundan gelen heading_path ile tek adimda bolum acma
        part = vault.read_note(self.root, rel, project="alpha", heading=hit["heading_path"])
        self.assertTrue(part["partial"])
        self.assertEqual(part["sha256"], hit["sha256"])
        self.assertNotIn("content", part)
        self.assertNotIn("body", part)
        self.assertIn("Varsayılan TTL 300 saniyedir.", part["section"])
        self.assertIn("Kod İçi Sahte Başlık", part["section"])
        self.assertNotIn("Arka plan işleri kuyruktan yürür.", part["section"])

        # Ust baslik acilinca alt baslik (TTL Politikasi) da dahil edilir
        parent = vault.read_note(self.root, rel, project="alpha", heading="Alpha Mimarisi > Önbellek")
        self.assertIn("Ana önbellek katmanı Redis kullanır.", parent["section"])
        self.assertIn("### TTL Politikası", parent["section"])
        self.assertNotIn("## Kuyruk", parent["section"])

        # Kod blogu icindeki sahte baslik bolum olarak acilamaz
        with self.assertRaises(VaultError):
            vault.read_note(self.root, rel, project="alpha", heading="Kod İçi Sahte Başlık")

    def test_line_range_read_and_validation(self) -> None:
        rel = self._write_multi_section_note()
        full = vault.read_note(self.root, rel, project="alpha")
        sliced = vault.read_note(self.root, rel, project="alpha", start_line=7, end_line=11)
        self.assertTrue(sliced["partial"])
        self.assertEqual(sliced["sha256"], full["sha256"])
        self.assertEqual(sliced["start_line"], 7)
        self.assertEqual(sliced["end_line"], 11)
        self.assertNotIn("content", sliced)
        self.assertIn("# Alpha Mimarisi", sliced["section"])

        # heading ile satir araligi birlikte verilemez
        with self.assertRaises(VaultError):
            vault.read_note(self.root, rel, project="alpha", heading="Kuyruk", start_line=1)
        with self.assertRaises(VaultError):
            vault.read_note(self.root, rel, project="alpha", start_line=10, end_line=5)
        with self.assertRaises(VaultError):
            vault.read_note(self.root, rel, project="alpha", start_line=999)

    def test_project_scoped_archive_section_read_and_isolation(self) -> None:
        arch = "archive/2026-12.md"
        (self.root / "archive").mkdir(exist_ok=True)
        (self.root / arch).write_text(
            "---\n"
            "title: Arşiv 2026-12\n"
            "kind: archive\n"
            "status: archived\n"
            "---\n"
            "# Arşiv — 2026-12\n\n"
            "<!-- proje: alpha -->\n"
            "## 2026-12-01 · Alpha Oturumu\n\n"
            "Alpha gizli arşiv notu.\n\n"
            "<!-- proje: beta -->\n"
            "## 2026-12-01 · Beta Oturumu\n\n"
            "Beta gizli arşiv notu.\n\n"
            "<!-- kurallar: Kurallar.md -->\n"
            "## Genel Eski Kural\n\n"
            "Genel arşiv metni.\n",
            encoding="utf-8",
        )
        vault.sync_index(self.root, self.state)

        # Proje kapsaminda tam arsiv okuma ve satir araligi REDDEDILIR
        with self.assertRaises(VaultError):
            vault.read_note(self.root, arch, project="alpha")
        with self.assertRaises(VaultError):
            vault.read_note(self.root, arch, project="alpha", start_line=1, end_line=15)

        # Alpha kendi arsiv bolumunu heading ile okuyabilir
        hits = vault.search_memory(
            self.root, "Alpha gizli arşiv", project="alpha", include_archived=True, state_dir=self.state,
        )
        self.assertTrue(any(h["doc_id"] == arch for h in hits))
        hpath = next(h["heading_path"] for h in hits if h["doc_id"] == arch)
        res = vault.read_note(self.root, arch, project="alpha", heading=hpath)
        self.assertTrue(res["partial"])
        self.assertIn("Alpha gizli arşiv notu.", res["section"])
        self.assertNotIn("Beta gizli arşiv notu.", res["section"])
        self.assertNotIn("Genel arşiv metni.", res["section"])
        self.assertNotIn("content", res)
        self.assertNotIn("frontmatter", res)

        # Alpha, Beta'nin veya genel arsivin bolumunu okuyamaz ve hata mesaji Beta basligini sizdirmaz
        with self.assertRaises(VaultError) as cm:
            vault.read_note(self.root, arch, project="alpha", heading="2026-12-01 · Beta Oturumu")
        self.assertNotIn("Beta Oturumu", str(cm.exception).split("erişilebilir başlıklar:")[-1])

        with self.assertRaises(VaultError):
            vault.read_note(self.root, arch, project="alpha", heading="Genel Eski Kural")

    def test_mcp_and_cli_partial_read(self) -> None:
        rel = self._write_multi_section_note()
        srv = McpServer(self.root, self.state, default_harness="claude")
        out = srv._call_tool("memory_read", {
            "cwd": str(self.repo_a), "path": rel, "heading": "Alpha Mimarisi > Kuyruk",
        })
        payload = json.loads(out["content"][0]["text"])
        self.assertTrue(payload["partial"])
        self.assertIn("Arka plan işleri kuyruktan yürür.", payload["section"])

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main([
                "read", "--profile", "personal", "--cwd", str(self.repo_a),
                rel, "--heading", "Alpha Mimarisi > Kuyruk",
            ])
        self.assertEqual(rc, 0)
        self.assertIn("Arka plan işleri kuyruktan yürür.", buf.getvalue())
        self.assertNotIn("Ana önbellek katmanı", buf.getvalue())

    def test_edge_cases_double_space_heading_duplicate_spans_and_trailing_newline(self) -> None:
        rel = "projects/alpha/Sinirlar.md"
        (self.root / rel).write_text(
            "# Ana  Başlık\n\n"
            "## Notlar\n"
            "İlk notlar bölümü.\n\n"
            "## Aradaki Bölüm\n"
            "İlgisiz ara içerik.\n\n"
            "## Notlar\n"
            "İkinci notlar bölümü.\n",
            encoding="utf-8",
        )
        vault.sync_index(self.root, self.state)

        # 1) Cift bosluklu baslik ham heading_path ile de tek boslukla da eslesmeli
        r_raw = vault.read_note(self.root, rel, project="alpha", heading="Ana  Başlık > Aradaki Bölüm")
        self.assertIn("İlgisiz ara içerik.", r_raw["section"])
        r_norm = vault.read_note(self.root, rel, project="alpha", heading="Ana Başlık > Aradaki Bölüm")
        self.assertIn("İlgisiz ara içerik.", r_norm["section"])

        # 2) Ayni baslik iki kez gectiginde aradaki ilgisiz satirlar ranges'a girmemeli
        dup = vault.read_note(self.root, rel, project="alpha", heading="Ana  Başlık > Notlar")
        self.assertEqual(len(dup["ranges"]), 2)
        self.assertEqual(dup["ranges"], [[3, 4], [9, 10]])
        self.assertNotIn("start_line", dup)
        self.assertNotIn("end_line", dup)
        self.assertIn("İlk notlar bölümü.", dup["section"])
        self.assertIn("İkinci notlar bölümü.", dup["section"])
        self.assertNotIn("İlgisiz ara içerik.", dup["section"])

        # 3) Sonunda newline olan 10 satirlik dosyada 11. satir reddedilmeli
        r10 = vault.read_note(self.root, rel, project="alpha", start_line=10, end_line=10)
        self.assertEqual(r10["section"], "İkinci notlar bölümü.")
        self.assertEqual(r10["total_lines"], 10)
        with self.assertRaises(VaultError):
            vault.read_note(self.root, rel, project="alpha", start_line=11)

        # 4) UTF-8 BOM + '...' ile kapanan YAML frontmatter govdeye karismamali
        bom_rel = "projects/alpha/BomNot.md"
        (self.root / bom_rel).write_bytes(
            ("\ufeff---\ntitle: BOM Notu\nproject: alpha\n...\nGiriş paragrafı.\n\n## Alt\nİçerik.\n").encode("utf-8")
        )
        bom_res = vault.read_note(self.root, bom_rel, project="alpha", heading="BOM Notu")
        self.assertEqual(bom_res["start_line"], 5)
        self.assertNotIn("title: BOM Notu", bom_res["section"])
        self.assertIn("Giriş paragrafı.", bom_res["section"])

        # 5) Cok satirli YAML aciklamasinda girintili '---' kapanis sayilmamali + 4-bosluk kod girintisi korunmali
        yaml_rel = "projects/alpha/YamlGirinti.md"
        (self.root / yaml_rel).write_text(
            "---\n"
            "title: Girinti Notu\n"
            "description: |\n"
            "  ilk satir\n"
            "  ---\n"
            "  ikinci satir\n"
            "project: alpha\n"
            "---\n\n"
            "    indented_code_line()\n\n"
            "## Alt Bölüm\n"
            "Metin.\n",
            encoding="utf-8",
        )
        y_res = vault.read_note(self.root, yaml_rel, project="alpha", heading="Girinti Notu")
        self.assertEqual(y_res["start_line"], 10)
        self.assertEqual(y_res["end_line"], 10)
        self.assertEqual(y_res["section"], "    indented_code_line()")
        self.assertNotIn("ikinci satir", y_res["section"])

        # 6) Yalniz tek H1 iceren notta (frontmatter title != H1) yedek title heading_path ile acilabilmeli
        h1_only = "projects/alpha/BosDevir.md"
        (self.root / h1_only).write_text(
            "---\ntitle: Alpha son oturum\nproject: alpha\n---\n# Alpha — Son Oturum\n",
            encoding="utf-8",
        )
        h1_res = vault.read_note(self.root, h1_only, project="alpha", heading="Alpha son oturum")
        self.assertEqual(h1_res["section"], "# Alpha — Son Oturum")
        self.assertEqual(h1_res["start_line"], 5)


if __name__ == "__main__":
    unittest.main()
