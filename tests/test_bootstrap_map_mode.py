"""PR-B: Ayarla acilan bootstrap harita modu (mode='map') testleri."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

from _helpers import IsolatedCase
from mem import cli, config, mcp_server, store, vault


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
            ("Önbellek Süresi Politikası", "Redis TTL süresi on beş dakika olacak", ["onbellek", "redis"]),
            ("Kuyruk Yeniden Deneme", "Kuyruk tüketicisi üstel geri çekilme uygular", ["kuyruk", "dayaniklilik"]),
            ("Önbellek Geçersiz Kılma", "Yazma sonrası önbellek anahtarı olayla silinir", ["onbellek", "olay"]),
            ("Kuyruk Ölü Mektup Kanalı", "Üç hatadan sonra kuyruk mesajı DLQ'ya gider", ["kuyruk"]),
            ("Önbellek Sıkıştırma Biçimi", "Büyük önbellek değerleri gzip ile saklanır", ["onbellek"]),
            ("Kuyruk Öncelik Katmanları", "Kritik kuyruk işleri ayrı kanala yönlenir", ["kuyruk"]),
            ("Önbellek Bölge Ayrımı", "Her kiracı önbellek önekiyle izole edilir", ["onbellek", "guvenlik"]),
            ("Kuyruk Geri Basınç Limiti", "Kuyruk derinliği üst sınırda üreticiyi yavaşlatır", []),
        ]
        created_ids = []
        for title, dec, tgs in topics:
            res = vault.record_decision(
                v, "svc-alpha", title, dec, context="önbellek kuyruk mimarisi", tags=tgs, state_dir=s,
            )
            self.assertEqual(res["status"], "created")
            created_ids.append(res["path"])
        # Shared knowledge decision
        vault.record_decision(
            v, None, "Ortak Önbellek Standardı", "Tüm servisler ortak önbellek öneki kullanır",
            context="önbellek standart", tags=["onbellek"], state_dir=s,
        )
        # Cross-project decision in svc-beta (must NEVER leak into svc-alpha)
        beta_dec = vault.record_decision(
            v, "svc-beta", "Beta Gizli Önbellek", "Yalnız beta önbellek kuyruk detayı",
            context="önbellek kuyruk", tags=["beta-ozel"], state_dir=s,
        )

        # 1. Without task_hint FIRST: tag-grouped topic index, no leak, no superseded, no bootstrap_hits inflation
        idx_res = vault.bootstrap_context(v, s, project="svc-alpha", mode="map")
        self.assertIn("Bilgi haritası (konu dizini)", idx_res["text"])
        ti = idx_res["topic_index"]
        self.assertIn("onbellek", [g["tag"] for g in ti["groups"]])
        self.assertIn("kuyruk", [g["tag"] for g in ti["groups"]])
        self.assertNotIn("beta-ozel", [g["tag"] for g in ti["groups"]])
        self.assertGreaterEqual(ti["untagged"], 1)
        self.assertIn("**onbellek**", idx_res["text"])
        self.assertIn("**etiketsiz**", idx_res["text"])
        self.assertNotIn("memory_search(...)", idx_res["text"])
        self.assertIn('memory_read("projects/svc-alpha/', idx_res["text"])
        self.assertNotIn("Beta Gizli Önbellek", idx_res["text"])
        # Topic index must NOT inflate bootstrap_hits on individual decisions
        conn = store.connect(s)
        try:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM doc_usage WHERE doc_id = ?", (created_ids[0],)
            ).fetchone()[0]
            self.assertEqual(cnt, 0)
        finally:
            conn.close()

        # 2. With task_hint: up to 8 relevant map entries (title + tags + memory_read, NO body summary spoiler)
        hint_res = vault.bootstrap_context(v, s, project="svc-alpha", task_hint="önbellek kuyruk", mode="map")
        self.assertIn("Bilgi haritası (görev ipucu", hint_res["text"])
        self.assertGreaterEqual(len(hint_res["map_items"]), 6)
        self.assertLessEqual(len(hint_res["map_items"]), 8)
        hint_ids = [e["doc_id"] for e in hint_res["map_items"]]
        self.assertNotIn(beta_dec["path"], hint_ids)
        self.assertNotIn(old_dec["path"], hint_ids)
        self.assertNotIn("Beta Gizli Önbellek", hint_res["text"])
        self.assertNotIn("Redis TTL süresi on beş dakika", hint_res["text"])
        self.assertIn("[onbellek", hint_res["text"])
        self.assertIn('memory_read("', hint_res["text"])

    def test_map_mode_quote_escaping_whole_line_fit_and_truncation_hints(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("edge-map")
        vault.register_project(v, "edge-map", [str(repo)], state_dir=s)

        # (A) Decision with double quotes in title/heading -> JSON-escaped in memory_read example
        q_dec = vault.record_decision(
            v, "edge-map", 'Karar "Özel" Katman', "Çift tırnaklı başlık testi",
            context="tırnaklı başlık arama testi", tags=["tirnak"], state_dir=s,
        )
        res_q = vault.bootstrap_context(v, s, project="edge-map", task_hint="tırnaklı başlık", mode="map")
        self.assertIn(r'heading="Karar \"Özel\" Katman"', res_q["text"])

        # (B) Whole-line fit: when remaining budget is too small for the full map line,
        # never slice mid-line and do NOT increment bootstrap_hits for the dropped doc.
        q_dec2 = vault.record_decision(
            v, "edge-map", "Uzun Başlıklı İkinci Karar Notu " + ("Z" * 80), "İkinci karar",
            context="benzersiz_sigmaz_sorgu", tags=["sigmaz"], state_dir=s,
        )
        # Measure mandatory+handoff length without hint, then choose budget leaving only ~140 chars
        base_res = vault.bootstrap_context(v, s, project="edge-map", mode="map", budget_chars=12000)
        base_prefix = base_res["text"].split("\n\n## Bilgi haritası")[0]
        tight_budget = max(500, len(base_prefix) + 210)
        tight_res = vault.bootstrap_context(
            v, s, project="edge-map", task_hint="benzersiz_sigmaz_sorgu", mode="map", budget_chars=tight_budget,
        )
        # Must NOT contain a half-sliced memory_read call; must skip map cleanly and NOT count bootstrap_hits
        self.assertIn("bütçe nedeniyle harita atlandı", tight_res["text"])
        conn = store.connect(s)
        try:
            row = conn.execute("SELECT bootstrap_hits FROM doc_usage WHERE doc_id = ?", (q_dec2["path"],)).fetchone()
            self.assertIsNone(row)
        finally:
            conn.close()

        # (C) Tight budget truncating 25 open threads + long latest session card preserves actionable paths/headings
        vault.finish_session(
            v, "edge-map", "Çok uzun son oturum kartı. " * 60,
            add_threads=[f"Açık görev maddesi numara {i} detayları" for i in range(1, 26)],
            session_id="edge-s1", harness="claude", state_dir=s,
        )
        trunc_res = vault.bootstrap_context(v, s, project="edge-map", mode="map", budget_chars=800)
        self.assertIn('memory_read("projects/edge-map/Acik-Konular.md")', trunc_res["text"])
        self.assertIn('memory_read("projects/edge-map/Son-Oturum.md", heading="', trunc_res["text"])
        self.assertIn("claude-edge-s1", trunc_res["text"])

    def test_topic_index_tag_only_search_and_concrete_untagged_line(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("tag-only")
        repo_other = self.make_repo("tag-other")
        vault.register_project(v, "tag-only", [str(repo)], state_dir=s)
        vault.register_project(v, "tag-other", [str(repo_other)], state_dir=s)

        # Two notes where 'zilverorkide' appears ONLY in frontmatter tags (not title or body)
        d1 = vault.record_decision(
            v, "tag-only", "Birinci Not", "Gövdede etiket kelimesi geçmiyor",
            tags=["zilverorkide"], state_dir=s,
        )
        d2 = vault.record_decision(
            v, "tag-only", "İkinci Not", "Başka bir düz açıklama metni",
            tags=["zilverorkide"], state_dir=s,
        )
        # Ten distractor notes with 'zilverorkide' in BOTH title and body, but WITHOUT the tag
        for i in range(1, 11):
            vault.record_decision(
                v, "tag-only", f"Zilverorkide Metin Notu {i}", f"Zilverorkide gövde içeriği varyant {i}",
                tags=["diger"], state_dir=s, force=True,
            )
        # Cross-project note with the same tag (must NOT appear in tag-only scope)
        vault.record_decision(
            v, "tag-other", "Diğer Proje Etiketli", "Karşı proje notu",
            tags=["zilverorkide"], state_dir=s,
        )

        idx_res = vault.bootstrap_context(v, s, project="tag-only", mode="map")
        self.assertIn('**zilverorkide** (2 not) → `memory_search(tags=["zilverorkide"])`', idx_res["text"])
        self.assertNotIn("memory_search(...)", idx_res["text"])

        # Exact tag lookup returns ONLY the 2 tagged notes in scope (0 distractors, 0 cross-project)
        hits = vault.search_memory(v, "", project="tag-only", tags=["zilverorkide"], state_dir=s)
        self.assertEqual({h["doc_id"] for h in hits}, {d1["path"], d2["path"]})

        # MCP memory_search(tags=[...]) without query works identically
        srv = mcp_server.McpServer(v, state_dir=s, default_cwd=str(repo))
        resp = srv.call_tool("memory_search", {"cwd": str(repo), "tags": ["zilverorkide"]})
        self.assertFalse(resp.get("isError", False))
        payload = json.loads(resp["content"][0]["text"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual({r["doc_id"] for r in payload["results"]}, {d1["path"], d2["path"]})

        # CLI `mem search --tag zilverorkide` without query works identically
        cli_hits = self._cli_json(
            "search", "--tag", "zilverorkide", "--profile", "personal", "--cwd", str(repo), "--json"
        )
        self.assertEqual({r["doc_id"] for r in cli_hits}, {d1["path"], d2["path"]})

    def test_tags_search_edge_cases_parity_candidate_limit_and_archive(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("edge-a")
        repo_b = self.make_repo("edge-b")
        vault.register_project(v, "edge-a", [str(repo_a)], state_dir=s)
        vault.register_project(v, "edge-b", [str(repo_b)], state_dir=s)

        # (1) Parity between topic index count and memory_search(tags=[...]) across active + draft + Kurallar.md + receipt
        c1 = vault.record_decision(v, "edge-a", "Önbellek Zaman Aşımı", "Redis TTL 10 dk olacak", tags=["esitlik"], state_dir=s)
        self.assertEqual(c1["status"], "created")
        (v / "projects" / "edge-a" / "taslak-not.md").write_text(
            "---\ntitle: Taslak Not\nkind: note\nproject: edge-a\nstatus: draft\ntags:\n  - esitlik\n---\n\nTaslak.\n",
            encoding="utf-8",
        )
        # Tag projects/edge-a/Kurallar.md and a session receipt with the same tag
        kur_path = v / "projects" / "edge-a" / "Kurallar.md"
        kur_txt = kur_path.read_text(encoding="utf-8")
        kur_path.write_text(kur_txt.replace("status: active\n", "status: active\ntags:\n  - esitlik\n", 1), encoding="utf-8")
        fin = vault.finish_session(v, "edge-a", "Etiketli makbuz testi", session_id="rec-tag", state_dir=s)
        rec_path = v / fin["receipt"]
        rec_txt = rec_path.read_text(encoding="utf-8")
        rec_path.write_text(rec_txt.replace("status: active\n", "status: active\ntags:\n  - esitlik\n", 1), encoding="utf-8")

        idx = vault.bootstrap_context(v, s, project="edge-a", mode="map")
        self.assertIn("aranabilir not", idx["text"])
        self.assertNotIn("aktif not", idx["text"])
        esitlik_grp = [g for g in idx["topic_index"]["groups"] if g["tag"] == "esitlik"][0]
        tag_hits = vault.search_memory(v, "", project="edge-a", tags=["esitlik"], limit=20, state_dir=s)
        self.assertEqual(esitlik_grp["count"], 4)
        self.assertEqual(len(tag_hits), 4)

        # (2) query + tags with >300 untagged strong FTS matches must NOT crowd out the 1 tagged match
        target = vault.record_decision(
            v, "edge-a", "Hedef Etiketli Not", "kalabalikterim hedef tekil",
            tags=["hedefetiket"], state_dir=s,
        )
        for i in range(308):
            (v / "projects" / "edge-a" / f"kalabalik-{i:03d}.md").write_text(
                f"---\ntitle: kalabalikterim {i}\nkind: note\nproject: edge-a\nstatus: active\n---\n\n"
                f"kalabalikterim kalabalikterim kalabalikterim {i}\n",
                encoding="utf-8",
            )
        qt_hits = vault.search_memory(
            v, "kalabalikterim", project="edge-a", tags=["hedefetiket"], state_dir=s,
        )
        self.assertEqual([h["doc_id"] for h in qt_hits], [target["path"]])

        # (3) Multi-project monthly archive with include_archived=True and tag-only search finds project B's section
        (v / "archive" / "2026-12.md").write_text(
            "---\ntitle: Arşiv 2026-12\nkind: note\nstatus: archived\ntags:\n  - arsivetiket\n---\n\n"
            "# Arşiv 2026-12\n\n"
            "<!-- proje: edge-a -->\n## 2026-12-01 · edge-a kartı\n\nEdge A arşiv metni.\n\n"
            "<!-- proje: edge-b -->\n## 2026-12-02 · edge-b kartı\n\nEdge B arşiv metni.\n",
            encoding="utf-8",
        )
        arch_hits = vault.search_memory(
            v, "", project="edge-b", tags=["arsivetiket"], include_archived=True, state_dir=s,
        )
        self.assertEqual(len(arch_hits), 1)
        self.assertEqual(arch_hits[0]["doc_id"], "archive/2026-12.md")
        self.assertIn("edge-b kartı", arch_hits[0]["heading_path"])
        self.assertIn("Edge B arşiv metni", arch_hits[0]["snippet"])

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
