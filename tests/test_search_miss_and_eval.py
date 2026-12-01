"""Kacan arama kaydi (memory_search_miss / mem miss) ve degerlendirme (mem eval) testleri."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from _helpers import IsolatedCase

from mem import cli, store, vault
from mem.dlp import DLPBlockedError
from mem.mcp_server import TOOLS, McpServer
from mem.vault import VaultError


class SearchMissAndEvalTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo_a = self.make_repo("alpha")
        self.repo_b = self.make_repo("beta")
        vault.register_project(self.root, "alpha", [self.repo_a], name="Alpha", state_dir=self.state)
        vault.register_project(self.root, "beta", [self.repo_b], name="Beta", state_dir=self.state)

    def test_record_miss_dedup_candidates_and_not_indexed(self) -> None:
        dec = vault.record_decision(
            self.root, "alpha", "Redis TTL 300s",
            "Redis üzerinde TTL değeri 300 saniye olarak sabitlenir.",
            state_dir=self.state,
        )
        res = vault.record_search_miss(
            self.root, self.repo_a, "önbellek ne zaman bayatlar", dec["path"],
            note="kelime farkı", state_dir=self.state, actor="claude",
        )
        self.assertEqual(res["status"], "recorded")
        self.assertEqual(res["path"], "projects/alpha/olcum/kacan-aramalar.jsonl")
        self.assertIsNone(res["record"]["initial_rank"])
        self.assertIn("önbellek", res["synonym_candidates"])
        self.assertTrue((self.root / res["path"]).is_file())

        # Ayni (query, expected) cifti tekrar yazilmaz
        dup = vault.record_search_miss(
            self.root, self.repo_a, "ÖNBELLEK ne zaman bayatlar", dec["path"],
            state_dir=self.state,
        )
        self.assertEqual(dup["status"], "duplicate")
        self.assertEqual(len(vault.list_search_misses(self.root, project="alpha")), 1)

        # .jsonl dosyasi FTS5 indeksine girmez
        vault.sync_index(self.root, self.state)
        conn = store.connect(self.state)
        try:
            row = conn.execute(
                "SELECT * FROM documents WHERE doc_id LIKE '%kacan-aramalar%'"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNone(row)

    def test_access_control_and_dlp_on_search_miss(self) -> None:
        dec_b = vault.record_decision(
            self.root, "beta", "Beta Kararı", "Yalnız Beta projesine ait karar.",
            state_dir=self.state,
        )
        # Alpha kapsamindan Beta'nin notu isaretlenemez
        with self.assertRaises(VaultError):
            vault.record_search_miss(
                self.root, self.repo_a, "herhangi sorgu", dec_b["path"], state_dir=self.state,
            )
        # Var olmayan not reddedilir
        with self.assertRaises(VaultError):
            vault.record_search_miss(
                self.root, self.repo_a, "herhangi sorgu", "projects/alpha/kararlar/yok.md",
                state_dir=self.state,
            )

        # work (dlp=block) profilinde gizli anahtar iceren sorgu reddedilir
        wroot, wstate = self.make_vault("work", name="work_vault", dlp_mode="block")
        wrepo = self.make_repo("wproj")
        vault.register_project(wroot, "wproj", [wrepo], state_dir=wstate)
        wd = vault.record_decision(wroot, "wproj", "Kuyruk Seçimi", "RabbitMQ kullanılır.", state_dir=wstate)
        secret_tok = "postgres://admin:S3cretPass99@db.internal:5432/prod"
        with self.assertRaises(DLPBlockedError):
            vault.record_search_miss(
                wroot, wrepo, f"anahtar {secret_tok}", wd["path"], state_dir=wstate,
            )
        self.assertFalse((wroot / "projects/wproj/olcum/kacan-aramalar.jsonl").exists())

    def test_eval_separates_misses_and_holdout_and_does_not_pollute_usage(self) -> None:
        d1 = vault.record_decision(
            self.root, "alpha", "Redis TTL 300s",
            "Redis üzerinde TTL değeri 300 saniye olarak sabitlenir.",
            state_dir=self.state,
        )
        d2 = vault.record_decision(
            self.root, "alpha", "Kuyruk Seçimi",
            "Arka plan işleri RabbitMQ üzerinden işlenir.",
            state_dir=self.state,
        )
        vault.record_search_miss(
            self.root, self.repo_a, "önbellek ne zaman bayatlar", d1["path"], state_dir=self.state,
        )
        holdout_file = self.root.parent / "holdout.json"
        holdout_file.write_text(
            json.dumps({
                "cases": [
                    {"project": "alpha", "query": "arka plan kuyruğu hangisi", "expected": d2["path"]},
                    {"project": "alpha", "query": "önbellek süresi ne kadar", "expected": d1["path"]},
                ]
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        before = vault.eval_search_misses(
            self.root, project="alpha", holdout_path=holdout_file, state_dir=self.state,
        )
        self.assertEqual(before["misses"]["total"], 1)
        self.assertEqual(before["misses"]["hit3"], 0)
        self.assertEqual(before["misses"]["still_missed"], 1)
        self.assertEqual(before["holdout"]["total"], 2)
        self.assertEqual(before["holdout"]["hit3"], 1)

        # synonyms.json ekleyince kayitli kacan da holdout da yukselir
        (self.root / "synonyms.json").write_text(
            json.dumps({"groups": [["önbellek", "redis", "ttl"]]}, ensure_ascii=False),
            encoding="utf-8",
        )
        after = vault.eval_search_misses(
            self.root, project="alpha", holdout_path=holdout_file, state_dir=self.state,
        )
        self.assertEqual(after["misses"]["hit3"], 1)
        self.assertEqual(after["misses"]["still_missed"], 0)
        self.assertEqual(after["holdout"]["hit3"], 2)

        # eval ve record_search_miss doc_usage sayacini kirletmemis olmali
        conn = store.connect(self.state)
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM doc_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(cnt, 0)

    def test_mcp_cli_and_doctor_integration(self) -> None:
        self.assertTrue(any(t["name"] == "memory_search_miss" for t in TOOLS))
        dec = vault.record_decision(
            self.root, "alpha", "Redis TTL 300s",
            "Redis üzerinde TTL değeri 300 saniye olarak sabitlenir.",
            state_dir=self.state,
        )
        srv = McpServer(self.root, self.state, default_harness="claude")
        out = srv._call_tool("memory_search_miss", {
            "cwd": str(self.repo_a),
            "query": "önbellek ne zaman bayatlar",
            "expected": dec["path"],
        })
        payload = json.loads(out["content"][0]["text"])
        self.assertEqual(payload["status"], "recorded")

        # CLI miss --list & eval & doctor
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["miss", "--profile", "personal", "--project", "alpha", "--list", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(buf.getvalue())), 1)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli.main(["eval", "--profile", "personal", "--project", "alpha", "--json"])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf2.getvalue())["misses"]["still_missed"], 1)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli.main(["doctor", "--profile", "personal", "--json"])
        self.assertEqual(rc3, 0)
        by_name = {c["name"]: c for c in json.loads(buf3.getvalue())["checks"]}
        self.assertIn("Kaçan aramalar", by_name)
        self.assertIn("hâlâ ilk 3 dışı=1", by_name["Kaçan aramalar"]["detail"])

    def test_append_preserves_malformed_and_custom_lines(self) -> None:
        dec = vault.record_decision(
            self.root, "alpha", "Redis TTL 300s",
            "Redis üzerinde TTL değeri 300 saniye olarak sabitlenir.",
            state_dir=self.state,
        )
        mpath = self.root / "projects/alpha/olcum/kacan-aramalar.jsonl"
        mpath.parent.mkdir(parents=True, exist_ok=True)
        # Elle yazilmis bozuk satir + ozel yorum satiri (sonda newline olmadan)
        mpath.write_text('{bozuk json\n{"yorum": "elle eklendi"}', encoding="utf-8")

        res = vault.record_search_miss(
            self.root, self.repo_a, "önbellek ne zaman bayatlar", dec["path"], state_dir=self.state,
        )
        self.assertEqual(res["status"], "recorded")
        lines = mpath.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0], "{bozuk json")
        self.assertEqual(lines[1], '{"yorum": "elle eklendi"}')
        self.assertEqual(json.loads(lines[2])["query"], "önbellek ne zaman bayatlar")

    def test_cli_eval_scopes_by_cwd_and_holdout_inherits_active_project(self) -> None:
        d_a = vault.record_decision(
            self.root, "alpha", "Alpha Önbellek", "Redis TTL 300s.", state_dir=self.state,
        )
        d_b = vault.record_decision(
            self.root, "beta", "Beta Kuyruk", "RabbitMQ kullanılır.", state_dir=self.state,
        )
        vault.record_search_miss(self.root, self.repo_a, "alpha kacan", d_a["path"], state_dir=self.state)
        vault.record_search_miss(self.root, self.repo_b, "beta kacan", d_b["path"], state_dir=self.state)

        # Proje etiketi olmayan holdout satiri etkin proje kapsamini devralmali
        holdout = self.root.parent / "holdout_noproj.json"
        holdout.write_text(
            json.dumps([
                {"query": "Redis TTL", "expected": d_a["path"]},
                {"project": "beta", "query": "RabbitMQ", "expected": d_b["path"]},
            ], ensure_ascii=False),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main([
                "eval", "--profile", "personal", "--cwd", str(self.repo_a),
                "--holdout", str(holdout), "--json",
            ])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        # Yalniz alpha kacani gelmeli, beta sismemeli
        self.assertEqual(data["misses"]["total"], 1)
        self.assertEqual(data["misses"]["rows"][0]["project"], "alpha")
        # Holdout'ta projesiz satir alpha olarak devralinir, beta satiri suzulur
        self.assertEqual(data["holdout"]["total"], 1)
        self.assertEqual(data["holdout"]["rows"][0]["project"], "alpha")
        self.assertTrue(data["holdout"]["rows"][0]["hit3"])


if __name__ == "__main__":
    unittest.main()
