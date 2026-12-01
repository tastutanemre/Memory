"""PR-B: Ayarla acilan bootstrap harita modu (mode='map') testleri."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

from _helpers import IsolatedCase
from mem import cli, config, mcp_server, vault


class BootstrapMapModeTests(IsolatedCase):
    def _cli_json(self, *argv: str, expect: int = 0) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(list(argv))
        self.assertEqual(code, expect, f"CLI exit={code} for {argv}: {buf.getvalue()}")
        return json.loads(buf.getvalue())

    def test_mode_precedence_and_validation(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("map-a")
        repo_b = self.make_repo("map-b")
        vault.register_project(v, "map-a", [str(repo_a)], state_dir=s, bootstrap_mode="map")
        vault.register_project(v, "map-b", [str(repo_b)], state_dir=s)

        # Default is strictly 'full' (opt-in)
        self.assertEqual(config.resolve_bootstrap_mode(v, project=None), "full")
        self.assertEqual(config.resolve_bootstrap_mode(v, project="map-b"), "full")
        # Project overrides default
        self.assertEqual(config.resolve_bootstrap_mode(v, project="map-a"), "map")
        # Call override beats project
        self.assertEqual(config.resolve_bootstrap_mode(v, project="map-a", override="full"), "full")

        # Vault setting overrides default; project still beats vault; override beats project
        meta_path = config.vault_meta_path(v)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["bootstrap_mode"] = "map"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        vault.register_project(v, "map-a", [str(repo_a)], state_dir=s, bootstrap_mode="full")

        self.assertEqual(config.resolve_bootstrap_mode(v, project=None), "map")
        self.assertEqual(config.resolve_bootstrap_mode(v, project="map-b"), "map")
        self.assertEqual(config.resolve_bootstrap_mode(v, project="map-a"), "full")
        self.assertEqual(config.resolve_bootstrap_mode(v, project="map-a", override="map"), "map")

        # Invalid modes rejected
        for bad in ("compact", "", 123, True):
            with self.assertRaises(ValueError):
                config.validate_bootstrap_mode(bad)
        with self.assertRaises(ValueError):
            vault.register_project(v, "map-b", [str(repo_b)], state_dir=s, bootstrap_mode="invalid")

    def test_map_mode_preserves_all_mandatory_rules(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("rules-proj")
        vault.register_project(v, "rules-proj", [str(repo)], state_dir=s)
        vault.add_rule(v, "global", "Üretim veritabanına elle yazma", reason="güvenlik", state_dir=s)
        vault.add_rule(v, "rules-proj", "Göç betiği tek yönlü olmalı", tags=["db"], state_dir=s)

        full_res = vault.bootstrap_context(v, s, project="rules-proj", mode="full")
        map_res = vault.bootstrap_context(v, s, project="rules-proj", mode="map")
        self.assertEqual(full_res["mode"], "full")
        self.assertEqual(map_res["mode"], "map")
        # Rules layer is completely untouched in map mode (tags do NOT make rules optional)
        self.assertIn("Üretim veritabanına elle yazma", map_res["text"])
        self.assertIn("Göç betiği tek yönlü olmalı", map_res["text"])
        self.assertEqual(full_res["global_rules"], map_res["global_rules"])
        self.assertEqual(full_res["project_rules"], map_res["project_rules"])

    def test_map_mode_handoff_latest_card_full_and_older_cards_indexed(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("handoff-proj")
        vault.register_project(v, "handoff-proj", [str(repo)], state_dir=s)

        # Add long free-form prose to Acik-Konular.md alongside open threads
        threads_path = v / "projects" / "handoff-proj" / "Acik-Konular.md"
        threads_path.write_text(
            "---\ntitle: handoff-proj açık konular\nkind: threads\nproject: handoff-proj\nstatus: active\n---\n\n"
            "# handoff-proj — Açık Konular\n\n"
            "## Mimari Notlar\n\n" + ("Uzun serbest not metni. " * 25) + "\n",
            encoding="utf-8",
        )

        vault.finish_session(
            v, "handoff-proj", "Birinci oturum detaylı özeti ESKI_BIR_METIN.",
            add_threads=["İlk açık görev"], session_id="s1", harness="claude", state_dir=s,
        )
        vault.finish_session(
            v, "handoff-proj", "İkinci oturum detaylı özeti ESKI_IKI_METIN.",
            add_threads=["İkinci açık görev"], session_id="s2", harness="claude", state_dir=s,
        )
        vault.finish_session(
            v, "handoff-proj", "Üçüncü en son oturum tam özeti SON_KART_TAM_METIN.",
            session_id="s3", harness="claude", state_dir=s,
        )

        map_res = vault.bootstrap_context(v, s, project="handoff-proj", mode="map")
        txt = map_res["text"]
        # Latest card is FULL
        self.assertIn("SON_KART_TAM_METIN", txt)
        # Older card bodies are NOT dumped; indexed via 1-line pointer
        self.assertNotIn("ESKI_BIR_METIN", txt)
        self.assertNotIn("ESKI_IKI_METIN", txt)
        self.assertIn("Önceki oturumlar", txt)
        self.assertIn("claude-s1", txt)
        self.assertIn("claude-s2", txt)
        # All open thread titles preserved with IDs; long free prose collapsed to pointer
        self.assertIn("İlk açık görev", txt)
        self.assertIn("İkinci açık görev", txt)
        self.assertIn('memory_read("projects/handoff-proj/Acik-Konular.md")', txt)
        self.assertNotIn("Uzun serbest not metni. " * 10, txt)

        # Full mode stays intact
        full_res = vault.bootstrap_context(v, s, project="handoff-proj", mode="full")
        self.assertIn("ESKI_BIR_METIN", full_res["text"])
        self.assertIn("SON_KART_TAM_METIN", full_res["text"])

    def test_map_mode_task_hint_and_topic_index_with_isolation(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("svc-alpha")
        repo_b = self.make_repo("svc-beta")
        vault.register_project(v, "svc-alpha", [str(repo_a)], state_dir=s)
        vault.register_project(v, "svc-beta", [str(repo_b)], state_dir=s)

        # 9 active decisions in svc-alpha on cache/queue topic + 1 superseded decision
        old_dec = vault.record_decision(
            v, "svc-alpha", "Eski Kuyruk Yaklaşımı", "Kuyruk bellekte tutulacak ESKI_SUP_KARAR",
            context="kuyruk önbellek", state_dir=s,
        )
        vault.record_decision(
            v, "svc-alpha", "Yeni Kuyruk Mimarisi", "Kuyruk kalıcı broker üzerinden akacak",
            context="kuyruk önbellek dağıtık", supersedes=[old_dec["path"]], state_dir=s,
        )
        topics = [
            ("Önbellek Süresi Politikası", "Redis TTL süresi on beş dakika olacak"),
            ("Kuyruk Yeniden Deneme", "Kuyruk tüketicisi üstel geri çekilme uygular"),
            ("Önbellek Geçersiz Kılma", "Yazma sonrası önbellek anahtarı olayla silinir"),
            ("Kuyruk Ölü Mektup Kanalı", "Üç hatadan sonra kuyruk mesajı DLQ'ya gider"),
            ("Önbellek Sıkıştırma Biçimi", "Büyük önbellek değerleri gzip ile saklanır"),
            ("Kuyruk Öncelik Katmanları", "Kritik kuyruk işleri ayrı kanala yönlenir"),
            ("Önbellek Bölge Ayrımı", "Her kiracı önbellek önekiyle izole edilir"),
            ("Kuyruk Geri Basınç Limiti", "Kuyruk derinliği üst sınırda üreticiyi yavaşlatır"),
        ]
        for title, dec in topics:
            res = vault.record_decision(
                v, "svc-alpha", title, dec, context="önbellek kuyruk mimarisi", state_dir=s,
            )
            self.assertEqual(res["status"], "created")
        # Shared knowledge decision
        shared_dec = vault.record_decision(
            v, None, "Ortak Önbellek Standardı", "Tüm servisler ortak önbellek öneki kullanır",
            context="önbellek standart", state_dir=s,
        )
        # Cross-project decision in svc-beta (must NEVER leak into svc-alpha)
        beta_dec = vault.record_decision(
            v, "svc-beta", "Beta Gizli Önbellek", "Yalnız beta önbellek kuyruk detayı",
            context="önbellek kuyruk", state_dir=s,
        )

        # 1. With task_hint: up to 8 relevant map entries with heading pointers, no leak, no superseded
        hint_res = vault.bootstrap_context(v, s, project="svc-alpha", task_hint="önbellek kuyruk", mode="map")
        self.assertIn("Bilgi haritası (görev ipucu", hint_res["text"])
        self.assertGreaterEqual(len(hint_res["map_items"]), 6)
        self.assertLessEqual(len(hint_res["map_items"]), 8)
        hint_ids = [e["doc_id"] for e in hint_res["map_items"]]
        self.assertNotIn(beta_dec["path"], hint_ids)
        self.assertNotIn(old_dec["path"], hint_ids)
        self.assertNotIn("Beta Gizli Önbellek", hint_res["text"])
        self.assertIn('memory_read("', hint_res["text"])

        # 2. Without task_hint: topic index of active scope + shared knowledge, no leak, no superseded
        idx_res = vault.bootstrap_context(v, s, project="svc-alpha", mode="map")
        self.assertIn("Bilgi haritası (konu dizini", idx_res["text"])
        idx_ids = [e["doc_id"] for e in idx_res["map_items"]]
        self.assertGreaterEqual(len(idx_ids), 6)
        self.assertLessEqual(len(idx_ids), 12)
        self.assertIn(shared_dec["path"], idx_ids)
        self.assertNotIn(beta_dec["path"], idx_ids)
        self.assertNotIn(old_dec["path"], idx_ids)
        self.assertNotIn("Beta Gizli Önbellek", idx_res["text"])

    def test_cli_mcp_and_doctor_for_bootstrap_mode(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("cli-map")
        added = self._cli_json(
            "project", "add", "cli-map", "--root", str(repo),
            "--bootstrap-mode", "map", "--profile", "personal", "--json",
        )
        self.assertEqual(added["bootstrap_mode"], "map")

        # CLI bootstrap picks up project's map mode automatically
        boot_cli = self._cli_json("bootstrap", "--profile", "personal", "--cwd", str(repo), "--json")
        self.assertEqual(boot_cli["mode"], "map")
        self.assertIn("Bilgi haritası", boot_cli["text"])

        # CLI --mode full overrides project's map mode
        boot_full = self._cli_json(
            "bootstrap", "--mode", "full", "--profile", "personal", "--cwd", str(repo), "--json"
        )
        self.assertEqual(boot_full["mode"], "full")
        self.assertNotIn("Bilgi haritası", boot_full["text"])

        # MCP memory_bootstrap supports mode parameter and rejects invalid values
        srv = mcp_server.McpServer(v, state_dir=s, default_cwd=str(repo))
        resp_map = srv.call_tool("memory_bootstrap", {"cwd": str(repo), "mode": "map"})
        self.assertFalse(resp_map.get("isError", False))
        self.assertIn("Bilgi haritası", resp_map["content"][0]["text"])
        resp_bad = srv.call_tool("memory_bootstrap", {"cwd": str(repo), "mode": "unknown"})
        self.assertTrue(resp_bad.get("isError"))

        # Corrupt bootstrap_mode in projects.json does not crash bootstrap; doctor emits WARN with slug
        projs = config.load_projects(v)
        projs[0]["bootstrap_mode"] = "broken"
        config.save_projects(v, projs)
        fallback = vault.bootstrap_context(v, s, project="cli-map")
        self.assertEqual(fallback["mode"], "full")
        doc = self._cli_json("doctor", "--profile", "personal", "--json")
        mchk = [c for c in doc["checks"] if c["name"] == "Bootstrap modu ayarı"][0]
        self.assertEqual(mchk["level"], "WARN")
        self.assertIn("cli-map", mchk["detail"])


if __name__ == "__main__":
    unittest.main()
