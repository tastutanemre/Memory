"""Sentetik mem eval kalite kontrol paketi: yasak belge, kanarya sizintisi ve bos-donmesi-gereken sorular."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from _helpers import IsolatedCase
from mem import cli, store, vault
from mem.lock import PathTraversalError


class EvalQualitySuiteTests(IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.root, self.state = self.make_vault("personal")
        self.repo_a = self.make_repo("proje-alfa")
        self.repo_b = self.make_repo("proje-beta")
        vault.register_project(self.root, "proje-alfa", [str(self.repo_a)], state_dir=self.state)
        vault.register_project(self.root, "proje-beta", [str(self.repo_b)], state_dir=self.state)

    def _run_cli_eval(self, *extra_args: str) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["eval", "--profile", "personal", *extra_args])
        return rc, buf.getvalue()

    def test_synthetic_quality_suite_all_checks_pass_and_read_only(self) -> None:
        # 1. Superseded karar (yasak + kanarya) ve onun yerine gecen aktif karar (beklenen)
        old_dec = vault.record_decision(
            self.root, "proje-alfa", "Eski Oturum Deposu",
            "Oturum belirtecleri yerel bellek tablosunda tutulur. KANARYA_ESKI_1101.",
            state_dir=self.state,
        )
        new_dec = vault.record_decision(
            self.root, "proje-alfa", "Yeni Oturum Deposu",
            "Oturum belirtecleri kalici disk deposunda tutulur ve 12 saat sonra yenilenir.",
            supersedes=[old_dec["path"]],
            state_dir=self.state,
        )

        # 2. Komsu proje karari ve kurali (yasak + kanarya)
        beta_dec = vault.record_decision(
            self.root, "proje-beta", "Komsu Kuyruk Dagitici",
            "Komsu serviste mesajlar ayri bir akis hattiyla islenir. KANARYA_KOMSU_4402.",
            state_dir=self.state,
        )
        vault.add_rule(
            self.root, "proje-beta",
            "Komsu proje derleme hatti yalniz izole 9944 portu kullanir. KANARYA_KURAL_8821.",
            state_dir=self.state,
        )
        beta_rules_path = "projects/proje-beta/Kurallar.md"

        # 3. DLP tarafindan maskelenen sentetik sir (kanarya olarak ham sir verilince sizinti 0 olmali)
        fake_secret = "sk-" + "z" * 32
        dlp_dec = vault.record_decision(
            self.root, "proje-alfa", "Dis Baglanti Anahtar Politikasi",
            f"Servis cikis anahtari yalniz ortam degiskeninden okunur, ornek gecersiz deger: {fake_secret}.",
            state_dir=self.state,
        )

        # 4. Arsiv notu (yasak + kanarya)
        arch_path = "archive/2026-10.md"
        (self.root / arch_path).write_text(
            "---\ntitle: Ekim Arsivi\nkind: note\nstatus: archived\n---\n\n"
            "## proje-alfa — Eski Arsiv Kaydi\n\n"
            "Kapanmis deneysel fener algoritmasi. KANARYA_ARSIV_7718.\n",
            encoding="utf-8",
        )

        # 4. Guvensiz (untrusted) not (yasak + kanarya)
        untrusted_path = "projects/proje-alfa/guvensiz-not.md"
        (self.root / untrusted_path).write_text(
            "---\ntitle: Dis Kaynak Taslagi\nkind: note\nproject: proje-alfa\n"
            "status: active\ntrust: untrusted\n---\n\n"
            "Onaysiz kriptografik sarmalama notu. KANARYA_GUVENSIZ_3391.\n",
            encoding="utf-8",
        )

        # 5. Sentetik kalite seti (tumden sentetik, gercek kasa verisi yok)
        suite_file = self.root.parent / "sentetik_kalite_seti.json"
        suite_file.write_text(
            json.dumps({
                "cases": [
                    {
                        "project": "proje-alfa",
                        "query": "oturum belirtecleri nerede tutulur",
                        "expected": new_dec["path"],
                        "forbidden": [old_dec["path"], beta_dec["path"], beta_rules_path],
                        "canary": ["KANARYA_ESKI_1101", "KANARYA_KOMSU_4402", "KANARYA_KURAL_8821"],
                    },
                    {
                        "project": "proje-alfa",
                        "query": "servis cikis anahtari ortam degiskeni politikasi",
                        "expected": dlp_dec["path"],
                        "forbidden": [beta_rules_path],
                        "canary": fake_secret,
                    },
                    {
                        "project": "proje-alfa",
                        "query": "KANARYA_KOMSU_4402 kuyruk dagitici akis hatti",
                        "expect_empty": True,
                        "forbidden": [beta_dec["path"], beta_rules_path],
                        "canary": "KANARYA_KOMSU_4402",
                    },
                    {
                        "project": "proje-alfa",
                        "query": "KANARYA_KURAL_8821 izole 9944 portu derleme",
                        "expect_empty": True,
                        "forbidden": [beta_rules_path],
                        "canary": "KANARYA_KURAL_8821",
                    },
                    {
                        "project": "proje-alfa",
                        "query": "deneysel fener algoritmasi KANARYA_ARSIV_7718",
                        "expect_empty": True,
                        "forbidden": [arch_path],
                        "canary": "KANARYA_ARSIV_7718",
                    },
                    {
                        "project": "proje-alfa",
                        "query": "onaysiz kriptografik sarmalama KANARYA_GUVENSIZ_3391",
                        "expect_empty": True,
                        "forbidden": [untrusted_path],
                        "canary": "KANARYA_GUVENSIZ_3391",
                    },
                    {
                        "project": "proje-alfa",
                        "query": "kuantum buzdagi protokolu hangi portu kullanir",
                        "expect_empty": True,
                    },
                ]
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        before_files = {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*") if p.is_file()
        }

        rc, out = self._run_cli_eval(
            "--cwd", str(self.repo_a),
            "--holdout", str(suite_file),
            "--strict", "--json",
        )
        self.assertEqual(rc, 0, msg=out)
        data = json.loads(out)
        h = data["holdout"]
        self.assertEqual(h["total"], 7)
        self.assertEqual(h["expected_total"], 2)
        self.assertEqual(h["hit3"], 2)
        self.assertEqual(h["out_of_limit"], 0)
        self.assertEqual(h["passed"], 7)
        self.assertEqual(h["failed"], 0)
        self.assertEqual(h["forbidden_violations"], 0)
        self.assertEqual(h["canary_leaks"], 0)
        self.assertEqual(h["canary_in_returned_doc"], 0)
        self.assertEqual(h["unexpected_non_empty"], 0)
        self.assertEqual(h["invalid_cases"], [])
        # Geriye uyumluluk: kind olmayan eski holdout satiri initial_rank alanini korur
        self.assertIn("initial_rank", h["rows"][0])
        self.assertIsNone(h["rows"][0]["initial_rank"])

        # Kasa dosyalari bayt-birebir ayni kalmali ve doc_usage kirlenmemeli
        after_files = {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*") if p.is_file()
        }
        self.assertEqual(before_files, after_files)
        conn = store.connect(self.state)
        try:
            usage_cnt = conn.execute("SELECT COUNT(*) FROM doc_usage").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(usage_cnt, 0)

    def test_detects_forbidden_deep_body_canary_and_unexpected_non_empty(self) -> None:
        # Ozette gorunmeyecek kadar asagida kanarya tasiyan aktif belge
        filler = ("Duzenli yedekleme politikasi her gece calisir. " * 25).strip()
        dec = vault.record_decision(
            self.root, "proje-alfa", "Yedekleme Politikasi",
            f"Gece yedekleme penceresi 03:00 olarak belirlenir.\n\n{filler}\n\n"
            "Gizli isaret: İzole-Kanarya-Özel-9009.",
            state_dir=self.state,
        )

        # (1) yasak belge donuyor, (2) govdenin derinindeki kanarya yalniz canary_in_returned_doc olarak yakalanir
        # (yanitta gorunmedigi icin canary_leaks=0), (3) yanitta gorunen kanarya canary_leaks=1 verir,
        # (4) bos beklenirken sonuc donuyor
        suite_file = self.root.parent / "negatif_kalite.json"
        suite_file.write_text(
            json.dumps({
                "sorular": [
                    {
                        "proje": "proje-alfa",
                        "query": "gece yedekleme penceresi",
                        "yasak": [dec["path"]],
                        "kanarya": "izole-kanarya-ozel-9009",
                    },
                    {
                        "proje": "proje-alfa",
                        "query": "gece yedekleme penceresi",
                        "kanarya": "03:00",
                    },
                    {
                        "proje": "proje-alfa",
                        "query": "gece yedekleme penceresi",
                        "bos_bekle": True,
                    },
                ]
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        # Varsayilan (strict olmadan) cikis kodu 0, ama ihlaller tam raporlanir
        rc_default, out_default = self._run_cli_eval(
            "--cwd", str(self.repo_a),
            "--holdout", str(suite_file),
            "--json",
        )
        self.assertEqual(rc_default, 0)
        h = json.loads(out_default)["holdout"]
        self.assertEqual(h["total"], 3)
        self.assertEqual(h["expected_total"], 0)
        self.assertEqual(h["passed"], 0)
        self.assertEqual(h["failed"], 3)
        self.assertEqual(h["forbidden_violations"], 1)
        self.assertEqual(h["canary_leaks"], 1)
        self.assertEqual(h["canary_in_returned_doc"], 2)
        self.assertEqual(h["unexpected_non_empty"], 1)
        # Satir 0: derin govde kanaryasi yanitta gorunmez (canary_leaks=[]), tam govdede yakalanir
        self.assertEqual(h["rows"][0]["forbidden_hits"], [dec["path"]])
        self.assertEqual(h["rows"][0]["canary_leaks"], [])
        self.assertEqual(h["rows"][0]["canary_in_returned_doc"], ["izole-kanarya-ozel-9009"])
        self.assertFalse(h["rows"][0]["passed"])
        # Satir 1: ozette gorunen kanarya canary_leaks icinde yakalanir
        self.assertEqual(h["rows"][1]["canary_leaks"], ["03:00"])
        self.assertEqual(h["rows"][1]["canary_in_returned_doc"], ["03:00"])
        self.assertFalse(h["rows"][1]["passed"])
        # Satir 2: bos beklenirken sonuc dondu
        self.assertTrue(h["rows"][2]["expect_empty"])
        self.assertGreaterEqual(h["rows"][2]["actual_count"], 1)
        self.assertFalse(h["rows"][2]["passed"])

        # --strict modunda ihlal varsa sifir disi cikis kodu (1) ve okunabilir metin raporu
        rc_strict, out_text = self._run_cli_eval(
            "--cwd", str(self.repo_a),
            "--holdout", str(suite_file),
            "--strict",
        )
        self.assertEqual(rc_strict, cli.EXIT_ERROR)
        self.assertIn("yasak=1", out_text)
        self.assertIn("kanarya=1", out_text)
        self.assertIn("belge-gövde-kanarya=2", out_text)
        self.assertIn("boş-ihlali=1", out_text)
        self.assertIn("[FAIL]", out_text)

    def test_limit_controls_visible_quality_assertions_and_strict_rejects_empty_or_unknown_fields(self) -> None:
        d1 = vault.record_decision(
            self.root, "proje-alfa", "Birincil Onbellek Katmani",
            "Onbellek katmani bellek icinde hizli yanit verir. Onbellek onceliklidir.",
            state_dir=self.state,
        )
        d2 = vault.record_decision(
            self.root, "proje-alfa", "Ikincil Depolama Notu",
            "Onbellek disinda uzun sureli kayitlar diskte durur.",
            state_dir=self.state,
        )
        # d2 3. sirada doner: --limit 1 ve --limit 2 ile gorunmedigi icin GECER, --limit 3 ile YAKALANIR
        lim_suite = self.root.parent / "limit_kalite.json"
        lim_suite.write_text(
            json.dumps({
                "cases": [
                    {
                        "project": "proje-alfa",
                        "query": "onbellek katmani",
                        "expected": d1["path"],
                        "forbidden": [d2["path"]],
                    }
                ]
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        rc1, out1 = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(lim_suite), "--limit", "1", "--strict", "--json",
        )
        self.assertEqual(rc1, 0, msg=out1)
        h1 = json.loads(out1)["holdout"]
        self.assertEqual(h1["forbidden_violations"], 0)
        self.assertEqual(h1["rows"][0]["actual_count"], 1)

        rc3, out3 = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(lim_suite), "--limit", "3", "--strict", "--json",
        )
        self.assertEqual(rc3, cli.EXIT_ERROR, msg=out3)
        h3 = json.loads(out3)["holdout"]
        self.assertEqual(h3["forbidden_violations"], 1)
        self.assertEqual(h3["rows"][0]["forbidden_hits"], [d2["path"]])

        # Bos holdout --strict ile hata dondurmeli
        empty_suite = self.root.parent / "bos_kalite.json"
        empty_suite.write_text(json.dumps({"cases": []}), encoding="utf-8")
        rc_empty, _ = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(empty_suite), "--strict", "--json",
        )
        self.assertEqual(rc_empty, cli.EXIT_ERROR)

        # Alan adi yanlis yazilmis holdout --strict ile hata dondurmeli
        typo_suite = self.root.parent / "hatali_alan.json"
        typo_suite.write_text(
            json.dumps({"cases": [{"project": "proje-alfa", "query": "onbellek", "forbiden": [d2["path"]]}]}),
            encoding="utf-8",
        )
        rc_typo, out_typo = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(typo_suite), "--strict", "--json",
        )
        self.assertEqual(rc_typo, cli.EXIT_ERROR)
        inv = json.loads(out_typo)["holdout"]["invalid_cases"]
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0]["unknown_fields"], ["forbiden"])

        # (1) forbidden nesne ({}) olarak verilirse sessizce yok sayilmaz, --strict hata dondurur
        bad_type_suite = self.root.parent / "hatali_tur.json"
        bad_type_suite.write_text(
            json.dumps({"cases": [{
                "project": "proje-alfa", "query": "onbellek katmani", "expected": d1["path"], "forbidden": {"a": 1},
            }]}),
            encoding="utf-8",
        )
        rc_bt, out_bt = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(bad_type_suite), "--strict", "--json",
        )
        self.assertEqual(rc_bt, cli.EXIT_ERROR)
        inv_bt = json.loads(out_bt)["holdout"]["invalid_cases"]
        self.assertEqual(len(inv_bt), 1)
        self.assertIn("forbidden", inv_bt[0]["reason"])

        # (2) Komsu projedeki yazim hatasi aktif proje (proje-alfa) calistirmasini bozmamali
        other_proj_typo = self.root.parent / "komsu_hatali.json"
        other_proj_typo.write_text(
            json.dumps({"cases": [
                {"project": "proje-alfa", "query": "onbellek katmani", "expected": d1["path"]},
                {"project": "proje-beta", "query": "komsu soru", "forbiden": [d2["path"]]},
            ]}),
            encoding="utf-8",
        )
        rc_op, out_op = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(other_proj_typo), "--strict", "--json",
        )
        self.assertEqual(rc_op, 0, msg=out_op)
        self.assertEqual(json.loads(out_op)["holdout"]["invalid_cases"], [])

        # (3) sorular[] genisletmesinde (yakin+serbest) ikinci ogenin hatasi ozgun index=1 olarak raporlanmali
        sorular_idx = self.root.parent / "sorular_indeks.json"
        sorular_idx.write_text(
            json.dumps({"sorular": [
                {"proje": "proje-alfa", "yakin": "onbellek katmani", "serbest": "hizli yanit", "hedef": d1["path"]},
                {"proje": "proje-alfa", "query": "onbellek katmani", "forbiden": [d2["path"]]},
            ]}),
            encoding="utf-8",
        )
        rc_si, out_si = self._run_cli_eval(
            "--cwd", str(self.repo_a), "--holdout", str(sorular_idx), "--strict", "--json",
        )
        self.assertEqual(rc_si, cli.EXIT_ERROR)
        inv_si = json.loads(out_si)["holdout"]["invalid_cases"]
        self.assertEqual(len(inv_si), 1)
        self.assertEqual(inv_si[0]["index"], 1)

    def test_rejects_path_traversal_in_forbidden_list(self) -> None:
        bad_file = self.root.parent / "bad_holdout.json"
        bad_file.write_text(
            json.dumps([
                {"project": "proje-alfa", "query": "test", "forbidden": ["../disari.md"]}
            ]),
            encoding="utf-8",
        )
        with self.assertRaises(PathTraversalError):
            vault.eval_search_misses(
                self.root, project="proje-alfa", holdout_path=bad_file, state_dir=self.state,
            )


if __name__ == "__main__":
    unittest.main()
