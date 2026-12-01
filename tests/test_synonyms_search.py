"""Faz 3: Cevrimdisi kasa esanlamlilari (synonyms.json) ile arama genisletme testleri."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout

from _helpers import IsolatedCase

from mem import cli, config, turkish, vault


class OfflineSynonymsSearchTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo = self.make_repo("svc")
        vault.register_project(self.root, "svc", [self.repo], name="Svc", state_dir=self.state)

    def test_single_word_and_multiword_synonym_expansion(self) -> None:
        d1 = vault.record_decision(
            self.root, "svc", "Redis TTL 300s",
            "Redis üzerinde TTL süresi 300 saniye olarak sabitlenir.",
            state_dir=self.state,
        )
        d2 = vault.record_decision(
            self.root, "svc", "Öneri Motoru LLM Kullanımı",
            "Öneri sıralaması deterministiktir; LLM yalnız etiketleme için kullanılır.",
            state_dir=self.state,
        )

        # synonyms.json yokken kelime ortusmesi olmayan serbest sorgular hedef kararlari bulmaz
        self.assertEqual(vault.search_memory(self.root, "önbellek ne zaman bayatlar", project="svc", state_dir=self.state), [])
        before2 = vault.search_memory(
            self.root, "tavsiye seçimi yapay zeka ile mi yapılır", project="svc", state_dir=self.state,
        )
        self.assertNotIn(d2["path"], [r["doc_id"] for r in before2])

        # synonyms.json ekleyince yeniden indeksleme gerekmeden hemen eslesir
        (self.root / "synonyms.json").write_text(
            json.dumps({
                "groups": [
                    ["önbellek", "cache", "redis", "ttl"],
                    ["tavsiye", "öneri", "sıralama"],
                    ["yapay zeka", "llm", "ai"],
                ]
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        res1 = vault.search_memory(self.root, "önbellek ne zaman bayatlar", project="svc", state_dir=self.state)
        self.assertTrue(res1 and res1[0]["doc_id"] == d1["path"])

        res2 = vault.search_memory(
            self.root, "tavsiye seçimi yapay zeka ile mi yapılır", project="svc", state_dir=self.state,
        )
        self.assertTrue(res2 and res2[0]["doc_id"] == d2["path"])

        # bootstrap task_hint de ayni synonyms.json'u kullanir
        boot = vault.bootstrap_context(
            self.root, self.state, cwd=self.repo, task_hint="önbellek ne zaman bayatlar",
        )
        self.assertIn(d1["path"], boot["text"])

    def test_synonyms_formats_and_malformed_file_fail_safe(self) -> None:
        # Top-level list bicimi
        (self.root / "synonyms.json").write_text(
            json.dumps([["proxy", "gateway"], ["kredi", "bakiye"]], ensure_ascii=False),
            encoding="utf-8",
        )
        self.assertEqual(len(config.load_synonyms(self.root)), 2)

        # Dict mapping bicimi
        (self.root / "synonyms.json").write_text(
            json.dumps({"proxy": ["gateway", "keepalive"]}, ensure_ascii=False),
            encoding="utf-8",
        )
        groups = config.load_synonyms(self.root)
        self.assertEqual(len(groups), 1)
        self.assertIn("gateway", groups[0])

        # Bozuk JSON: arama kirilmaz ([] doner), doctor WARN verir
        (self.root / "synonyms.json").write_text("{bozuk json", encoding="utf-8")
        self.assertEqual(config.load_synonyms(self.root), [])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["doctor", "--profile", "personal", "--json"])
        self.assertEqual(rc, 0)
        by_name = {c["name"]: c for c in json.loads(buf.getvalue())["checks"]}
        self.assertEqual(by_name["Eşanlamlılar (synonyms.json)"]["level"], "WARN")

    def test_synonym_expansion_cap_and_fts_safety(self) -> None:
        huge = [["deneme"] + [f"terim{i}" for i in range(60)]]
        extras = turkish.expand_synonyms("deneme", huge, max_extra=10)
        self.assertEqual(len(extras), 10)
        # Ozel karakterler FTS5 enjeksiyonuna yol acmamali
        expr = turkish.query_fts_expression('proxy "test"*', [["proxy", 'gate"way*']])
        self.assertNotIn("*", expr)


if __name__ == "__main__":
    unittest.main()
