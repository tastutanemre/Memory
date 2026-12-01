"""PR #18: Oturum yazim dokumu (state_dir/writelog.jsonl) ve salt-okuma geri alma onizlemesi."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta
import io
import json
import shutil
import unittest

from _helpers import IsolatedCase
from mem import cli, lock, mcp_server, vault, writelog


class SessionWritesAndUndoTests(IsolatedCase):
    def _cli_json(self, *argv: str, expect: int = 0) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli.main(list(argv))
        self.assertEqual(code, expect, f"CLI exit={code} for {argv}: {buf.getvalue()}")
        return json.loads(buf.getvalue())

    def test_astra_acceptance_three_notes_and_index_rebuild_survival(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("svc-demo")
        vault.register_project(v, "svc-demo", [str(repo)], state_dir=s)

        # Prepare 3 existing notes before Session A
        d_clean = vault.record_decision(v, "svc-demo", "Önbellek TTL", "Redis anahtarları 15 dakika tutulacak", state_dir=s)["path"]
        d_stolen = vault.record_decision(v, "svc-demo", "Kuyruk Limiti", "İşçi kuyruğu en fazla 8 paralel görev alır", state_dir=s)["path"]
        d_nobak = vault.record_decision(v, "svc-demo", "İzleme Aralığı", "Sağlık kontrolü her 30 saniyede bir çalışır", state_dir=s)["path"]

        # Session A modifies all 3 notes
        for doc_id, old, new in (
            (d_clean, "Redis anahtarları 15 dakika tutulacak", "Oturum A güncellemesi 1"),
            (d_stolen, "İşçi kuyruğu en fazla 8 paralel görev alır", "Oturum A güncellemesi 2"),
            (d_nobak, "Sağlık kontrolü her 30 saniyede bir çalışır", "Oturum A güncellemesi 3"),
        ):
            cur_sha = vault.read_note(v, doc_id, project="svc-demo", state_dir=s)["sha256"]
            vault.patch_note(
                v, doc_id, cur_sha, [{"old": old, "new": new}],
                project="svc-demo", state_dir=s, actor="claude", session_id="oturum-a", harness="claude",
            )

        # Session B modifies d_stolen AFTER Session A
        sha_stolen = vault.read_note(v, d_stolen, project="svc-demo", state_dir=s)["sha256"]
        vault.patch_note(
            v, d_stolen, sha_stolen, [{"old": "Oturum A güncellemesi 2", "new": "Oturum B üzerine yazdı"}],
            project="svc-demo", state_dir=s, actor="codex", session_id="oturum-b", harness="codex",
        )

        # Delete backup directory for d_nobak to simulate missing backup
        bdir_nobak = vault._backup_dir_for_doc(s, d_nobak)
        if bdir_nobak.exists():
            shutil.rmtree(bdir_nobak)

        # Snapshot raw bytes of all 3 files BEFORE preview
        before_bytes = {p: (v / p).read_bytes() for p in (d_clean, d_stolen, d_nobak)}

        # Run read-only undo preview
        plan = vault.session_undo_preview(v, "oturum-a", harness="claude", project="svc-demo", state_dir=s)
        self.assertFalse(plan["applied"])
        self.assertEqual(plan["session"], "claude-oturum-a")
        self.assertEqual(plan["summary"], {"candidates": 1, "skipped": 2, "already_at_target": 0})

        by_doc = {n["doc_id"]: n for n in plan["notes"]}
        self.assertEqual(by_doc[d_clean]["undo_action"], "candidate")
        self.assertTrue(by_doc[d_clean]["backup_available"])
        self.assertFalse(by_doc[d_clean]["modified_after"])
        self.assertIsNotNone(by_doc[d_clean]["backup_path"])

        self.assertEqual(by_doc[d_stolen]["undo_action"], "skip")
        self.assertEqual(by_doc[d_stolen]["reason_code"], "modified_by_other_session")
        self.assertTrue(by_doc[d_stolen]["modified_after"])
        self.assertIn("codex-oturum-b", by_doc[d_stolen]["later_writers"])

        self.assertEqual(by_doc[d_nobak]["undo_action"], "skip")
        self.assertEqual(by_doc[d_nobak]["reason_code"], "missing_backup")
        self.assertFalse(by_doc[d_nobak]["backup_available"])

        # Files MUST be byte-identical after preview
        for p, raw in before_bytes.items():
            self.assertEqual((v / p).read_bytes(), raw)

        # Delete SQLite index completely and rebuild via sync_index -> writelog MUST survive!
        for fname in ("index.sqlite3", "index.sqlite3-wal", "index.sqlite3-shm"):
            fp = s / fname
            if fp.exists():
                fp.unlink()
        vault.sync_index(v, s)

        plan_after = vault.session_undo_preview(v, "oturum-a", harness="claude", project="svc-demo", state_dir=s)
        self.assertEqual(plan_after["summary"], {"candidates": 1, "skipped": 2, "already_at_target": 0})
        by_doc2 = {n["doc_id"]: n for n in plan_after["notes"]}
        self.assertEqual(by_doc2[d_clean]["undo_action"], "candidate")
        self.assertEqual(by_doc2[d_stolen]["reason_code"], "modified_by_other_session")
        self.assertEqual(by_doc2[d_nobak]["reason_code"], "missing_backup")

    def test_external_edit_created_note_and_multi_write_chain(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("svc-chain")
        vault.register_project(v, "svc-chain", [str(repo)], state_dir=s)

        # Existing note patched TWICE by the same session -> chain resolves back to original pre-session sha
        d_chain = vault.record_decision(v, "svc-chain", "Zincir Notu", "Sürüm 0", state_dir=s)["path"]
        orig_sha = lock.sha256_bytes((v / d_chain).read_bytes())

        sha1 = vault.patch_note(
            v, d_chain, orig_sha, [{"old": "Sürüm 0", "new": "Sürüm 1"}],
            project="svc-chain", state_dir=s, actor="claude", session_id="s-chain", harness="claude",
        )["sha256"]
        vault.patch_note(
            v, d_chain, sha1, [{"old": "Sürüm 1", "new": "Sürüm 2"}],
            project="svc-chain", state_dir=s, actor="claude", session_id="s-chain", harness="claude",
        )

        # New decision created by the same session -> created_by_session (skip)
        d_new = vault.record_decision(
            v, "svc-chain", "Yeni Karar", "Oturumda doğdu",
            state_dir=s, actor="claude", session_id="s-chain", harness="claude",
        )["path"]

        # Another note modified externally after session write -> modified_externally (skip)
        d_ext = vault.record_decision(v, "svc-chain", "Dış Değişiklik", "İlk hal", state_dir=s)["path"]
        sha_ext = lock.sha256_bytes((v / d_ext).read_bytes())
        vault.patch_note(
            v, d_ext, sha_ext, [{"old": "İlk hal", "new": "Oturum hali"}],
            project="svc-chain", state_dir=s, actor="claude", session_id="s-chain", harness="claude",
        )
        (v / d_ext).write_text((v / d_ext).read_text(encoding="utf-8") + "\nElle eklenen satır.\n", encoding="utf-8")

        plan = vault.session_undo_preview(v, "s-chain", harness="claude", project="svc-chain", state_dir=s)
        by_doc = {n["doc_id"]: n for n in plan["notes"]}
        self.assertEqual(by_doc[d_chain]["undo_action"], "candidate")
        self.assertEqual(by_doc[d_chain]["writes"], 2)
        self.assertEqual(by_doc[d_chain]["before_sha256"], orig_sha)

        self.assertEqual(by_doc[d_new]["undo_action"], "skip")
        self.assertEqual(by_doc[d_new]["reason_code"], "created_by_session")

        self.assertEqual(by_doc[d_ext]["undo_action"], "skip")
        self.assertEqual(by_doc[d_ext]["reason_code"], "modified_externally")
        self.assertIn("external", by_doc[d_ext]["later_writers"])

    def test_scope_isolation_ambiguous_harness_cli_mcp_and_retention(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("iso-a")
        repo_b = self.make_repo("iso-b")
        vault.register_project(v, "iso-a", [str(repo_a)], state_dir=s)
        vault.register_project(v, "iso-b", [str(repo_b)], state_dir=s)

        # Write in iso-a and iso-b under the same raw session_id across two harnesses
        vault.finish_session(v, "iso-a", "A oturumu", session_id="ortak", harness="claude", state_dir=s)
        vault.finish_session(v, "iso-a", "A codex oturumu", session_id="ortak", harness="codex", state_dir=s)
        vault.finish_session(v, "iso-b", "B gizli oturumu", session_id="ortak", harness="claude", state_dir=s)

        # Scope isolation: iso-a MUST NOT see iso-b notes or receipts
        w_a = vault.session_writes(v, session_id="ortak", harness="claude", project="iso-a", state_dir=s)
        self.assertTrue(w_a["notes"])
        self.assertTrue(all(not n["doc_id"].startswith("projects/iso-b/") for n in w_a["notes"]))
        # Receipts in w_a must belong to iso-a (only 1 receipt for claude-ortak in iso-a)
        rec_notes = [n for n in w_a["notes"] if n["doc_id"].startswith("receipts/")]
        self.assertEqual(len(rec_notes), 1)

        # Ambiguous raw session_id across claude & codex without harness raises ValueError on undo preview
        with self.assertRaises(ValueError):
            vault.session_undo_preview(v, "ortak", project="iso-a", state_dir=s)

        # CLI session-writes (listing + filtered) and session-undo
        cli_list = self._cli_json("session-writes", "--profile", "personal", "--cwd", str(repo_a), "--json")
        self.assertGreaterEqual(len(cli_list["sessions"]), 2)
        cli_undo = self._cli_json(
            "session-undo", "--session", "ortak", "--harness", "claude",
            "--profile", "personal", "--cwd", str(repo_a), "--json",
        )
        self.assertFalse(cli_undo["applied"])
        self.assertEqual(cli_undo["session"], "claude-ortak")

        # MCP memory_session_writes & memory_session_undo
        srv = mcp_server.McpServer(v, state_dir=s, default_cwd=str(repo_a))
        r_w = srv.call_tool("memory_session_writes", {"cwd": str(repo_a), "session_id": "ortak", "harness": "claude"})
        self.assertFalse(r_w.get("isError", False))
        self.assertEqual(json.loads(r_w["content"][0]["text"])["session"], "claude-ortak")

        r_u = srv.call_tool("memory_session_undo", {"cwd": str(repo_a), "session_id": "ortak", "harness": "claude"})
        self.assertFalse(r_u.get("isError", False))
        self.assertFalse(json.loads(r_u["content"][0]["text"])["applied"])

        # 30-day retention pruning + corrupt JSONL line resilience
        old_ts = (datetime.now() - timedelta(days=45)).isoformat(timespec="seconds")
        fresh_ts = datetime.now().isoformat(timespec="seconds")
        wpath = writelog.writelog_path(s)
        wpath.write_text(
            json.dumps({"ts": old_ts, "session": "claude-eski", "harness": "claude", "doc_id": "Core.md"}) + "\n"
            + "{bozuk-json\n"
            + json.dumps({"ts": fresh_ts, "session": "claude-taze", "harness": "claude", "doc_id": "Core.md"}) + "\n",
            encoding="utf-8",
        )
        loaded = writelog.load_writelog(s)
        self.assertEqual([r["session"] for r in loaded], ["claude-taze"])
        # Appending a new entry prunes old + corrupt rows atomically
        writelog.append_writelog(s, [{"ts": fresh_ts, "session": "claude-yeni", "harness": "claude", "doc_id": "Core.md"}])
        raw_lines = [ln for ln in wpath.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(raw_lines), 2)
        self.assertEqual([json.loads(ln)["session"] for ln in raw_lines], ["claude-taze", "claude-yeni"])

    def test_long_session_id_prefix_collision_and_receipt_patch_project(self):
        v, s = self.make_vault("personal")
        repo_a = self.make_repo("long-a")
        repo_b = self.make_repo("long-b")
        vault.register_project(v, "long-a", [str(repo_a)], state_dir=s)
        vault.register_project(v, "long-b", [str(repo_b)], state_dir=s)

        # (1) Two sessions on the same harness sharing first 24+ chars MUST remain distinct in writelog
        d = vault.record_decision(v, "long-a", "Vardiya Notu", "Başlangıç durumu", state_dir=s)["path"]
        sid_morning = "2026-12-01-ortak-uzun-oturum-sabah"
        sid_evening = "2026-12-01-ortak-uzun-oturum-aksam"
        sha0 = lock.sha256_bytes((v / d).read_bytes())
        sha1 = vault.patch_note(
            v, d, sha0, [{"old": "Başlangıç durumu", "new": "Sabah güncellemesi"}],
            project="long-a", state_dir=s, actor="claude", session_id=sid_morning, harness="claude",
        )["sha256"]
        vault.patch_note(
            v, d, sha1, [{"old": "Sabah güncellemesi", "new": "Akşam güncellemesi"}],
            project="long-a", state_dir=s, actor="claude", session_id=sid_evening, harness="claude",
        )

        morning_plan = vault.session_undo_preview(v, sid_morning, harness="claude", project="long-a", state_dir=s)
        m_note = [n for n in morning_plan["notes"] if n["doc_id"] == d][0]
        self.assertEqual(m_note["undo_action"], "skip")
        self.assertEqual(m_note["reason_code"], "modified_by_other_session")
        self.assertTrue(m_note["modified_after"])
        self.assertIn(f"claude-{sid_evening}", m_note["later_writers"])

        # Finishing both long-ID sessions produces TWO distinct receipts AND TWO distinct Son-Oturum cards,
        # and session_tag matches writelog session 1:1 so copying session_tag into session_writes finds them.
        fin_m1 = vault.finish_session(v, "long-a", "Sabah kapanışı", session_id=sid_morning, harness="claude", state_dir=s)
        fin_e = vault.finish_session(v, "long-a", "Akşam kapanışı", session_id=sid_evening, harness="claude", state_dir=s)
        self.assertNotEqual(fin_m1["receipt"], fin_e["receipt"])
        self.assertEqual(fin_m1["session_tag"], f"claude-{sid_morning}")
        self.assertEqual(fin_e["session_tag"], f"claude-{sid_evening}")
        self.assertIn("Sabah kapanışı", (v / fin_m1["receipt"]).read_text(encoding="utf-8"))
        self.assertIn("Akşam kapanışı", (v / fin_e["receipt"]).read_text(encoding="utf-8"))
        son_txt = (v / "projects" / "long-a" / "Son-Oturum.md").read_text(encoding="utf-8")
        self.assertIn("Sabah kapanışı", son_txt)
        self.assertIn("Akşam kapanışı", son_txt)
        # Querying session_writes with finish's exact session_tag finds the receipt + Son-Oturum
        w_by_tag = vault.session_writes(v, session_id=fin_m1["session_tag"], project="long-a", state_dir=s)
        self.assertIn(fin_m1["receipt"], {n["doc_id"] for n in w_by_tag["notes"]})
        fin_m2 = vault.finish_session(v, "long-a", "Sabah kapanışı güncel", session_id=sid_morning, harness="claude", state_dir=s)
        self.assertEqual(fin_m2["receipt"], fin_m1["receipt"])

        # (2) Patching a project's own receipt records project metadata -> visible in own project, hidden in neighbor
        fin = vault.finish_session(v, "long-a", "İlk makbuz özeti", session_id="rec-orig", harness="claude", state_dir=s)
        rec_id = fin["receipt"]
        rec_sha = lock.sha256_bytes((v / rec_id).read_bytes())
        vault.patch_note(
            v, rec_id, rec_sha, [{"old": "İlk makbuz özeti", "new": "Düzeltilmiş makbuz özeti"}],
            project="long-a", state_dir=s, actor="claude", session_id="rec-patch-sess", harness="claude",
        )
        own_w = vault.session_writes(v, session_id="rec-patch-sess", harness="claude", project="long-a", state_dir=s)
        self.assertEqual([n["doc_id"] for n in own_w["notes"]], [rec_id])
        # Neighbor project MUST see 0 notes AND 0 out_of_scope_writes (no cross-project count leak)
        neighbor_w = vault.session_writes(v, session_id="rec-patch-sess", harness="claude", project="long-b", state_dir=s)
        self.assertEqual(neighbor_w["notes"], [])
        self.assertEqual(neighbor_w["out_of_scope_writes"], 0)

        # Own project's rule removal writes to archive/YYYY-MM.md -> counted in own out_of_scope_writes, 0 in neighbor
        vault.add_rule(v, "long-a", "Arşivlenecek geçici kural", session_id="arch-sess", harness="claude", state_dir=s)
        vault.add_rule(v, "long-a", "Arşivlenecek geçici kural", remove=True, session_id="arch-sess", harness="claude", state_dir=s)
        arch_own = vault.session_writes(v, session_id="arch-sess", harness="claude", project="long-a", state_dir=s)
        self.assertEqual(arch_own["out_of_scope_writes"], 1)
        arch_neighbor = vault.session_writes(v, session_id="arch-sess", harness="claude", project="long-b", state_dir=s)
        self.assertEqual(arch_neighbor["out_of_scope_writes"], 0)

    def test_mcp_default_session_id_rotation_and_writelog_failure_warning(self):
        v, s = self.make_vault("personal")
        repo = self.make_repo("mcp-flow")
        vault.register_project(v, "mcp-flow", [str(repo)], state_dir=s)

        srv = mcp_server.McpServer(v, state_dir=s, default_cwd=str(repo), default_harness="claude-desktop")

        # 1. Unnamed decide + rule + patch + finish ALL share the same MCP default session
        r_dec = json.loads(srv.call_tool("memory_decide", {
            "cwd": str(repo), "title": "Kimliksiz Karar", "decision": "Otomatik oturum kimliği testi",
        })["content"][0]["text"])
        r_rule = json.loads(srv.call_tool("memory_rule", {
            "cwd": str(repo), "rule": "Kimliksiz kural ekleme testi",
        })["content"][0]["text"])
        r_patch = json.loads(srv.call_tool("memory_patch", {
            "cwd": str(repo), "path": r_dec["path"], "expected_sha256": r_dec["sha256"],
            "edits": [{"old": "Otomatik oturum kimliği testi", "new": "Otomatik oturum kimliği güncellendi"}],
        })["content"][0]["text"])
        r_fin1 = json.loads(srv.call_tool("memory_finish", {
            "cwd": str(repo), "summary": "Birinci kimliksiz oturum özeti",
        })["content"][0]["text"])

        sid1 = r_fin1["session"]
        self.assertEqual(r_dec["session"], sid1)
        self.assertEqual(r_rule["session"], sid1)
        self.assertEqual(r_patch["session"], sid1)
        self.assertEqual(r_fin1["session_tag"], sid1)

        w1 = json.loads(srv.call_tool("memory_session_writes", {
            "cwd": str(repo), "session_id": sid1,
        })["content"][0]["text"])
        w1_docs = {n["doc_id"] for n in w1["notes"]}
        self.assertIn(r_dec["path"], w1_docs)
        self.assertIn("projects/mcp-flow/Kurallar.md", w1_docs)
        self.assertIn(r_fin1["receipt"], w1_docs)

        # 2. Second unnamed memory_finish on the SAME McpServer rotates to a NEW session and preserves 1st receipt
        r_fin2 = json.loads(srv.call_tool("memory_finish", {
            "cwd": str(repo), "summary": "İkinci kimliksiz oturum özeti",
        })["content"][0]["text"])
        self.assertNotEqual(r_fin2["session"], sid1)
        self.assertNotEqual(r_fin2["receipt"], r_fin1["receipt"])
        self.assertIn("Birinci kimliksiz oturum özeti", (v / r_fin1["receipt"]).read_text(encoding="utf-8"))

        # Explicit session_id twice still updates the SAME receipt (idempotent retry preserved)
        r_exp1 = json.loads(srv.call_tool("memory_finish", {
            "cwd": str(repo), "summary": "Sabit ilk", "session_id": "sabit-tekrar",
        })["content"][0]["text"])
        r_exp2 = json.loads(srv.call_tool("memory_finish", {
            "cwd": str(repo), "summary": "Sabit güncel", "session_id": "sabit-tekrar",
        })["content"][0]["text"])
        self.assertEqual(r_exp1["receipt"], r_exp2["receipt"])

        # 3. Unassigned writes (session=None) are counted instead of silently dropped
        vault.record_decision(v, "mcp-flow", "Oturumsuz Karar", "Kimliksiz doğrudan çağrı", state_dir=s)
        summary_all = vault.session_writes(v, project="mcp-flow", state_dir=s)
        self.assertGreaterEqual(summary_all["unassigned_writes"], 1)

        # 4. If writelog.jsonl write fails (e.g. path blocked by directory), note still saves AND warning is returned
        wpath = writelog.writelog_path(s)
        wpath.unlink()
        wpath.mkdir()
        try:
            cur_sha = vault.read_note(v, r_dec["path"], project="mcp-flow", state_dir=s)["sha256"]
            p_res = vault.patch_note(
                v, r_dec["path"], cur_sha,
                [{"old": "Otomatik oturum kimliği güncellendi", "new": "Günlük hatasında bile not yazıldı"}],
                project="mcp-flow", state_dir=s, session_id="warn-test", harness="claude",
            )
            self.assertEqual(p_res["status"], "patched")
            self.assertEqual(p_res["writelog"], "failed")
            self.assertIn("writelog_warning", p_res)
            self.assertIn("Günlük hatasında bile not yazıldı", (v / r_dec["path"]).read_text(encoding="utf-8"))
        finally:
            wpath.rmdir()


if __name__ == "__main__":
    unittest.main()
