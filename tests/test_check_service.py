"""核对台服务与网页流程：建核对、漏敲定位、归属不明、标注冲突回退、重标。"""

import os
import tempfile
import unittest

from app.app import create_app
from app import check_service, planner, service


class CheckFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
        self.app = create_app(self.db)
        self.app.config["TESTING"] = True
        self.client = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()

    # ---------- helpers ----------
    def _completed_session(self, hand=3, next_strike=5, target=6, limit=8):
        """建一张调校单并按计划回填到完工，返回其 id；完工时 next_strike=7。"""
        resp = self.client.post("/sessions", data={
            "hand": hand, "next_strike": next_strike, "target": target,
            "limit": limit, "strategy": planner.STRATEGY_MIN_STRIKES,
        })
        sid = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        session = service.get_session(sid)
        while session["status"] == "active" and session["pending"]:
            p = session["pending"]
            self.client.post(f"/sessions/{sid}/confirm", data={
                "actual_hand": p["to_hand"], "actual_next": p["to_next"],
                "actual_strikes": p["planned_strikes"], "step_id": p["id"],
            })
            session = service.get_session(sid)
        self.assertEqual(session["status"], "completed")
        return sid

    def _check_form(self, sid_a, sid_b, sounds, **over):
        form = {
            "session_a": sid_a, "session_b": sid_b,
            "first_a": 1000, "interval_a": 1000, "jitter_a": 30,
            "first_b": 1500, "interval_b": 800, "jitter_b": 30,
            "sounds": ",".join(str(s) for s in sounds),
        }
        form.update(over)
        return form

    def _create_check(self, form):
        resp = self.client.post("/checks", data=form)
        self.assertEqual(resp.status_code, 302, resp.data)
        return int(resp.headers["Location"].rstrip("/").split("/")[-1])

    # ---------- 建单约束 ----------
    def test_requires_two_distinct_completed_sessions(self):
        sid = self._completed_session()
        # 只有一张完工单时，页面仍可打开但建单会被拒（同单）
        resp = self.client.post("/checks", data=self._check_form(
            sid, sid, [1000, 1500]))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不同的完工单", resp.get_data(as_text=True))

    def test_rejects_active_session(self):
        sid_a = self._completed_session()
        # 建一张不完工的 active 单
        resp = self.client.post("/sessions", data={
            "hand": 3, "next_strike": 5, "target": 6, "limit": 8,
            "strategy": planner.STRATEGY_MIN_STRIKES,
        })
        sid_active = int(resp.headers["Location"].rstrip("/").split("/")[-1])
        self.assertEqual(service.get_session(sid_active)["status"], "active")
        resp = self.client.post("/checks", data=self._check_form(
            sid_a, sid_active, [1000, 1500]))
        self.assertEqual(resp.status_code, 400)
        self.assertIn("已完工", resp.get_data(as_text=True))

    def test_expected_counts_come_from_completed_orders(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session(hand=1, next_strike=1, target=2, limit=2)
        # 两张单完工时 next_strike 分别为 7 与 3
        self.assertEqual(service.get_session(sid_a)["next_strike"], 7)
        self.assertEqual(service.get_session(sid_b)["next_strike"], 3)
        check_id = self._create_check(self._check_form(
            sid_a, sid_b, [1000] * 9))  # 声数不对 -> no_match，但参数已落库
        check = check_service.get_check(check_id)
        self.assertEqual((check["expected_a"], check["expected_b"]), (7, 3))

    # ---------- 核对结论 ----------
    def test_complete_verdict_when_all_strikes_present(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        # A 应敲 7 下：1000..7000；B 应敲 7 下：1500,2300,...6300
        sounds = []
        for k in range(7):
            sounds.append(1000 + k * 1000 + 5)      # A
            sounds.append(1500 + k * 800 - 4)       # B
        sounds.sort()
        check_id = self._create_check(self._check_form(sid_a, sid_b, sounds))
        check = check_service.get_check(check_id)
        self.assertEqual(check["result"].verdict, "complete")
        self.assertEqual(len(check["result"].solutions), 1)

    def test_miss_verdict_identifies_clock_and_strike(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        # 先生成两钟齐全的 14 声，再删掉 A 第 2 击（2005 = 2000+5）
        full = []
        for k in range(7):
            full.append(1000 + k * 1000 + 5)   # A
            full.append(1500 + k * 800 - 4)    # B
        full.sort()
        sounds = [t for t in full if t != 2005]
        self.assertEqual(len(sounds), 13)
        check_id = self._create_check(self._check_form(sid_a, sid_b, sounds))
        check = check_service.get_check(check_id)
        self.assertEqual(check["result"].verdict, "miss_a")
        self.assertEqual(check["result"].solutions[0].misses, {"A": 2})

    def test_no_match_prompts_relisten(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        check_id = self._create_check(self._check_form(
            sid_a, sid_b, list(range(1, 15))))
        check = check_service.get_check(check_id)
        self.assertFalse(check["result"].feasible)
        self.assertEqual(check["result"].verdict, "no_match")
        self.assertIn("重听", check["result"].reason)

    def test_ambiguous_returns_per_sound_attributions(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        # 同节奏两钟：把首击/间隔改成一致，制造同刻与漏敲歧义
        form = self._check_form(
            sid_a, sid_b,
            [1002, 1008, 2003, 3001, 3007, 4002, 4009,
             5003, 5006, 6004, 6010, 7002, 7008],
            first_b=1000, interval_b=1000)
        check_id = self._create_check(form)
        check = check_service.get_check(check_id)
        self.assertEqual(check["result"].verdict, "ambiguous")
        self.assertEqual(check["result"].possible_miss_sources, ["A", "B"])
        # 逐声视图里至少有一声在不同分法中归属不同
        disputed = [s for s in check["per_sound"]
                    if len(s["possible_sources"]) == 2]
        self.assertTrue(disputed)

    # ---------- 标注 / 改标 / 冲突回退 ----------
    def _ambiguous_check(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        form = self._check_form(
            sid_a, sid_b,
            [1002, 1008, 2003, 3001, 3007, 4002, 4009,
             5003, 5006, 6004, 6010, 7002, 7008],
            first_b=1000, interval_b=1000)
        return self._create_check(form)

    def test_label_resolves_ambiguity_and_persists(self):
        check_id = self._ambiguous_check()
        before = check_service.get_check(check_id)
        self.assertEqual(before["result"].verdict, "ambiguous")
        # 2003 是第 3 声（index 2）；标成 B 后 A 必漏第 2 击
        resp = self.client.post(f"/checks/{check_id}/label", data={
            "sound_index": 2, "source": "B",
        })
        self.assertEqual(resp.status_code, 302)
        after = check_service.get_check(check_id)
        self.assertEqual(after["labels"], {2: "B"})
        self.assertEqual(after["result"].verdict, "miss_a")
        self.assertTrue(all(s.assign[2] == "B"
                            for s in after["result"].solutions))

    def test_conflicting_label_is_rolled_back(self):
        check_id = self._ambiguous_check()
        before = check_service.get_check(check_id)
        # 先做一个有效标注
        self.client.post(f"/checks/{check_id}/label",
                         data={"sound_index": 0, "source": "A"})
        mid = check_service.get_check(check_id)
        self.assertEqual(mid["labels"], {0: "A"})
        stored_verdict = mid["verdict"]

        # 再提一个让所有分法失效的标注：把同一组同刻声都压给 A
        resp = self.client.post(f"/checks/{check_id}/label", data={
            "sound_index": 1, "source": "A",
        })
        self.assertEqual(resp.status_code, 302)  # 以 flash 报错，页面回跳
        rolled = check_service.get_check(check_id)
        # 新标注被退回：旧标注、旧结论不变
        self.assertEqual(rolled["labels"], {0: "A"})
        self.assertEqual(rolled["verdict"], stored_verdict)
        kinds = [e["kind"] for e in rolled["events"]]
        self.assertIn("label_rejected", kinds)
        self.assertIn("labeled", kinds)

    def test_relabel_and_clear_restore_ambiguity(self):
        check_id = self._ambiguous_check()
        self.client.post(f"/checks/{check_id}/label",
                         data={"sound_index": 2, "source": "B"})
        self.assertEqual(check_service.get_check(check_id)["result"].verdict,
                         "miss_a")
        # 改标成 A -> 结论翻成 B 漏
        self.client.post(f"/checks/{check_id}/label",
                         data={"sound_index": 2, "source": "A"})
        relabeled = check_service.get_check(check_id)
        self.assertEqual(relabeled["labels"], {2: "A"})
        self.assertEqual(relabeled["result"].verdict, "miss_b")
        # 清除标注 -> 回到归属不明
        self.client.post(f"/checks/{check_id}/label",
                         data={"sound_index": 2, "label_action": "clear"})
        cleared = check_service.get_check(check_id)
        self.assertEqual(cleared["labels"], {})
        self.assertEqual(cleared["result"].verdict, "ambiguous")

    def test_label_index_out_of_range_rejected(self):
        check_id = self._ambiguous_check()
        with self.assertRaises(service.ServiceError):
            check_service.label_sound(check_id,
                                      {"sound_index": 99, "source": "A"})

    # ---------- 页面与接口 ----------
    def test_pages_and_api_render(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        check_id = self._create_check(self._check_form(
            sid_a, sid_b, [1000 + k for k in range(14)]))  # no_match 也能开页
        page = self.client.get(f"/checks/{check_id}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("核对单", page.get_data(as_text=True))
        listing = self.client.get("/checks")
        self.assertEqual(listing.status_code, 200)
        api = self.client.get(f"/api/checks/{check_id}")
        self.assertEqual(api.status_code, 200)
        payload = api.get_json()
        self.assertEqual(payload["expected_a"], 7)
        self.assertIn("solutions", payload["result"])

    def test_delete_check_removes_it(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        check_id = self._create_check(self._check_form(
            sid_a, sid_b, [1000 + k for k in range(14)]))
        resp = self.client.post(f"/checks/{check_id}/delete")
        self.assertEqual(resp.status_code, 302)
        with self.assertRaises(service.ServiceError):
            check_service.get_check(check_id)

    def test_bad_sound_text_rejected(self):
        sid_a = self._completed_session()
        sid_b = self._completed_session()
        form = self._check_form(sid_a, sid_b, [1000])
        form["sounds"] = "1000, abc, 2000"
        resp = self.client.post("/checks", data=form)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("不是整数", resp.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
