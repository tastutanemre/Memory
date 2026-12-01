"""Proje kurali {tags:} / harness:* filtresi ve bootstrap cift acik konu temizligi testleri."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stdout

from _helpers import IsolatedCase

from mem import cli, vault
from mem.mcp_server import McpServer


class ProjectRuleTagsAndBootstrapDedupTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo = self.make_repo("demo")
        vault.register_project(
            self.root, "demo", [self.repo], name="Demo",
            tags=["python"], state_dir=self.state,
        )

    def test_project_topic_tags_kept_by_default_and_filtered_when_tags_given(self) -> None:
        vault.add_rule(self.root, "demo", "Her zaman unit test yaz.", state_dir=self.state)
        vault.add_rule(
            self.root, "demo", "Yerel Windows Docker'a dokunma.",
            tags=["docker", "dev-test-server"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "demo", "Emülatörü iş bitince kapat.",
            tags=["android", "qa"], state_dir=self.state,
        )

        # Varsayilan bootstrap (tags=None): proje ici konu etiketli kurallar sessizce gizlenmez
        default_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo)
        self.assertIn("Her zaman unit test yaz.", default_res["text"])
        self.assertIn("Yerel Windows Docker'a dokunma.", default_res["text"])
        self.assertIn("Emülatörü iş bitince kapat.", default_res["text"])
        self.assertNotIn("etiketli proje kuralı", default_res["text"])

        # Acik tags=['qa']: etiketsiz + qa eslesen kalir, docker gizlenir
        qa_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, tags=["qa"])
        self.assertIn("Her zaman unit test yaz.", qa_res["text"])
        self.assertIn("Emülatörü iş bitince kapat.", qa_res["text"])
        self.assertNotIn("Yerel Windows Docker'a dokunma.", qa_res["text"])
        self.assertIn('1 etiketli proje kuralı', qa_res["text"])
        self.assertIn('projects/demo/Kurallar.md', qa_res["text"])

        # Acik tags=[]: yalniz etiketsiz kurallar kalir
        empty_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, tags=[])
        self.assertIn("Her zaman unit test yaz.", empty_res["text"])
        self.assertNotIn("Yerel Windows Docker'a dokunma.", empty_res["text"])
        self.assertNotIn("Emülatörü iş bitince kapat.", empty_res["text"])
        self.assertIn('2 etiketli proje kuralı', empty_res["text"])

    def test_project_and_global_harness_tags_filter_by_caller_harness(self) -> None:
        vault.add_rule(
            self.root, "demo", "Opus PR inceleme prosedürü.",
            tags=["harness:claude"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "demo", "Astra merge sınırı.",
            tags=["harness-codex", "qa"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "global", "Genel Claude notu.",
            tags=["harness:claude"], state_dir=self.state,
        )

        # Claude cagrisi: claude kurallarini gorur, codex kuralini gormez
        c_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, harness="claude")
        self.assertIn("Opus PR inceleme prosedürü.", c_res["text"])
        self.assertIn("Genel Claude notu.", c_res["text"])
        self.assertNotIn("Astra merge sınırı.", c_res["text"])
        self.assertIn("1 etiketli proje kuralı", c_res["text"])

        # Codex cagrisi: codex kuralini gorur, claude kurallarini gormez
        x_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, harness="codex")
        self.assertIn("Astra merge sınırı.", x_res["text"])
        self.assertNotIn("Opus PR inceleme prosedürü.", x_res["text"])
        self.assertNotIn("Genel Claude notu.", x_res["text"])

        # Codex + tags=['android']: harness uyuyor ama topic uymuyor -> gizlenir
        x_and = vault.bootstrap_context(
            self.root, self.state, cwd=self.repo, harness="codex", tags=["android"],
        )
        self.assertNotIn("Astra merge sınırı.", x_and["text"])

        # Harness bilinmiyorsa (None veya 'mcp'): fail-open, hicbir kural gizlenmez
        for h in (None, "mcp"):
            open_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, harness=h)
            self.assertIn("Opus PR inceleme prosedürü.", open_res["text"])
            self.assertIn("Astra merge sınırı.", open_res["text"])
            self.assertIn("Genel Claude notu.", open_res["text"])

    def test_harness_family_matches_claude_desktop_to_claude_but_keeps_exact_exclusive(self) -> None:
        vault.add_rule(
            self.root, "demo", "Claude ailesi proje kuralı.",
            tags=["harness-claude"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "demo", "Yalnız Claude Desktop proje kuralı.",
            tags=["harness-claude-desktop"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "demo", "Codex proje kuralı.",
            tags=["harness-codex"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "global", "Claude ailesi genel kuralı.",
            tags=["harness-claude"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "global", "Yalnız Claude Desktop genel kuralı.",
            tags=["harness-claude-desktop"], state_dir=self.state,
        )

        # claude-desktop: hem harness-claude (aile) hem harness-claude-desktop (tam ad) gorunur; codex gizlenir
        cd_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, harness="claude-desktop")
        self.assertIn("Claude ailesi proje kuralı.", cd_res["text"])
        self.assertIn("Yalnız Claude Desktop proje kuralı.", cd_res["text"])
        self.assertIn("Claude ailesi genel kuralı.", cd_res["text"])
        self.assertIn("Yalnız Claude Desktop genel kuralı.", cd_res["text"])
        self.assertNotIn("Codex proje kuralı.", cd_res["text"])

        # claude: yalniz harness-claude gorunur; harness-claude-desktop ve harness-codex gizlenir
        c_res = vault.bootstrap_context(self.root, self.state, cwd=self.repo, harness="claude")
        self.assertIn("Claude ailesi proje kuralı.", c_res["text"])
        self.assertIn("Claude ailesi genel kuralı.", c_res["text"])
        self.assertNotIn("Yalnız Claude Desktop proje kuralı.", c_res["text"])
        self.assertNotIn("Yalnız Claude Desktop genel kuralı.", c_res["text"])
        self.assertNotIn("Codex proje kuralı.", c_res["text"])

        # Harness verilmeden veya 'mcp' ile hicbir kural gizlenmez
        for h in (None, "mcp"):
            raw = vault.bootstrap_context(self.root, self.state, cwd=self.repo, harness=h)
            self.assertIn("Claude ailesi proje kuralı.", raw["text"])
            self.assertIn("Yalnız Claude Desktop proje kuralı.", raw["text"])
            self.assertIn("Codex proje kuralı.", raw["text"])
            self.assertIn("Yalnız Claude Desktop genel kuralı.", raw["text"])

    def test_bootstrap_strips_duplicate_open_threads_from_last_session_only_in_output(self) -> None:
        vault.finish_session(
            self.root, self.repo, "İlk görev tamamlandı.",
            add_threads=["RC4 onayı bekle", "Prod compose ekle"],
            refs=["PR #10"], session_id="s1", harness="claude", state_dir=self.state,
        )
        # Diskteki Son-Oturum.md dokunulmamis olmali
        son_disk = (self.root / "projects/demo/Son-Oturum.md").read_text(encoding="utf-8")
        self.assertIn("**Açık konular:**", son_disk)
        self.assertIn("- RC4 onayı bekle", son_disk)

        # Bootstrap ciktisinda Acik konular ustte 1 kez gorunmeli, Son oturum icinde tekrarlanmamali
        res = vault.bootstrap_context(self.root, self.state, cwd=self.repo)
        txt = res["text"]
        self.assertIn("## Açık konular (demo)", txt)
        self.assertIn("RC4 onayı bekle", txt)
        self.assertIn("Prod compose ekle", txt)
        self.assertEqual(txt.count("RC4 onayı bekle"), 1)
        self.assertEqual(txt.count("Prod compose ekle"), 1)
        self.assertNotIn("**Açık konular:**", txt)
        self.assertIn("İlk görev tamamlandı.", txt)
        self.assertIn("**Kaynaklar:** PR #10", txt)

    def test_strip_session_open_threads_preserves_fenced_code_and_missing_threads_file(self) -> None:
        sample = (
            "## 2026-11-30 10:00 · claude-s1\n\n"
            "Özet.\n\n"
            "```markdown\n"
            "**Açık konular:**\n"
            "- kod bloğu içi korunmalı\n"
            "```\n\n"
            "**Açık konular:**\n"
            "- gerçek tekrar silinmeli\n\n"
            "**Kaynaklar:** test\n"
        )
        cleaned = vault._strip_session_open_threads(sample)
        self.assertIn("- kod bloğu içi korunmalı", cleaned)
        self.assertNotIn("- gerçek tekrar silinmeli", cleaned)
        self.assertIn("**Kaynaklar:** test", cleaned)

        # Acik-Konular.md yoksa Son-Oturum.md'deki acik konular korunur
        vault.finish_session(
            self.root, self.repo, "İş bitti.",
            add_threads=["Sadece son oturumda kalan"],
            session_id="s2", harness="claude", state_dir=self.state,
        )
        (self.root / "projects/demo/Acik-Konular.md").unlink()
        res = vault.bootstrap_context(self.root, self.state, cwd=self.repo)
        self.assertIn("**Açık konular:**", res["text"])
        self.assertIn("Sadece son oturumda kalan", res["text"])

    def test_mcp_and_cli_bootstrap_pass_harness_and_tags(self) -> None:
        vault.add_rule(
            self.root, "demo", "Yalnız Claude kuralı.",
            tags=["harness:claude"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "demo", "Yalnız QA kuralı.",
            tags=["qa"], state_dir=self.state,
        )
        vault.add_rule(
            self.root, "demo", "Yalnız Android kuralı.",
            tags=["android"], state_dir=self.state,
        )

        srv = McpServer(self.root, self.state, default_harness="codex")
        out = srv._call_tool("memory_bootstrap", {"cwd": str(self.repo), "tags": ["qa"]})
        txt = out["content"][0]["text"]
        self.assertIn("Yalnız QA kuralı.", txt)
        self.assertNotIn("Yalnız Claude kuralı.", txt)
        self.assertNotIn("Yalnız Android kuralı.", txt)

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main([
                "bootstrap", "--profile", "personal",
                "--cwd", str(self.repo), "--harness", "claude", "--tag", "android",
            ])
        self.assertEqual(rc, 0)
        cli_out = buf.getvalue()
        self.assertIn("Yalnız Claude kuralı.", cli_out)
        self.assertIn("Yalnız Android kuralı.", cli_out)
        self.assertNotIn("Yalnız QA kuralı.", cli_out)


if __name__ == "__main__":
    unittest.main()
