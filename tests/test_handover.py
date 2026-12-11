import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from app.access import Actor
from app.domain.contracts import MAIN, POLICY
from app.errors import BusinessError
from app.jsoncodec import dump
from app.service import CatalogService
from tests.support import CatalogCase, PUBLISHER, VIEWER

EMPTY_QUERY = {**MAIN, "site": "south"}


class HandoverFixture(CatalogCase):
    def publish_new_version(self, generation):
        staged = self.edit("stage", {"policy": {**POLICY, "handover": True}}, "handover-stage")
        return self.edit("publish", {"revision": staged["revision"],
                                     "expected_generation": generation}, "handover-publish")["generation"]

    def shoot(self, actor, query, generation=None):
        result = self.catalog.search(actor, query, observe=True)
        if generation is not None:
            self.assertEqual(result["generation"], generation)
        return result

    def complete(self, actor, impression_id, item_id):
        return self.catalog.add_feedback(actor, {"impression_id": impression_id, "item_id": item_id,
                                                 "event": "completed"})

    def seed_old_version(self):
        """前版：8 个班组查片，2 个一直空手，6 个领到片，其中 4 个先报完工。"""
        old = self.seed()
        groups = [Actor(f"旧-{index:02d}", "viewer") for index in range(1, 9)]
        served = {}
        for actor in groups[:6]:
            result = self.shoot(actor, MAIN, old)
            served[actor.name] = (result["impression_id"], result["items"][0]["id"])
        for actor in groups[6:]:
            self.shoot(actor, EMPTY_QUERY, old)
        for actor in groups[:4]:
            self.complete(actor, *served[actor.name])
        return old, groups, served


class HandoverTests(HandoverFixture):
    """交班汇总：按班组而不是按查片次数统计版次，并给出支援版次。"""

    def test_version_columns_report_groups_not_impressions(self):
        old, groups, served = self.seed_old_version()
        new = self.publish_new_version(old)
        cross = groups[4]
        newcomer = Actor("新-02", "viewer")
        crossed = self.shoot(cross, MAIN, new)
        self.complete(cross, crossed["impression_id"], crossed["items"][0]["id"])
        self.shoot(newcomer, EMPTY_QUERY, new)

        report = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual((report["参与组数"], report["空手组数"], report["完工组数"]), (2, 1, 1))
        self.assertEqual((report["previous"]["参与组数"], report["previous"]["空手组数"],
                          report["previous"]["完工组数"]), (8, 2, 4))

    def test_original_impression_counts_are_kept_for_accounting(self):
        old, groups, served = self.seed_old_version()
        new = self.publish_new_version(old)
        cross = groups[4]
        crossed = self.shoot(cross, MAIN, new)
        self.complete(cross, crossed["impression_id"], crossed["items"][0]["id"])
        self.shoot(Actor("新-02", "viewer"), EMPTY_QUERY, new)

        report = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(report["impressions"], 2)
        self.assertEqual(report["nonempty_impressions"], 1)
        self.assertEqual(report["previous"]["impressions"], 8)
        self.assertEqual(report["previous"]["nonempty_impressions"], 6)
        self.assertAlmostEqual(report["previous"]["empty_result_rate"], 0.25)

    def test_repeated_empty_checks_do_not_add_waiting_groups(self):
        old, groups, served = self.seed_old_version()
        waiting = groups[6]
        for _ in range(24):
            self.shoot(waiting, EMPTY_QUERY, old)

        report = self.catalog.measurements(PUBLISHER, old)
        self.assertEqual((report["参与组数"], report["空手组数"], report["完工组数"]), (8, 2, 4))
        self.assertEqual(report["impressions"], 32)
        # 仍然是同样两组在等片，空查次数只抬高按次数算的空查比例。
        self.assertAlmostEqual(report["empty_result_rate"], round(26 / 32, 6))

    def test_late_receipt_raises_only_the_old_version_completion(self):
        old, groups, served = self.seed_old_version()
        new = self.publish_new_version(old)
        cross = groups[4]
        crossed = self.shoot(cross, MAIN, new)
        self.complete(cross, crossed["impression_id"], crossed["items"][0]["id"])
        self.shoot(Actor("新-02", "viewer"), EMPTY_QUERY, new)

        self.assertEqual(self.catalog.measurements(PUBLISHER, new)["previous"]["完工组数"], 4)
        # 断网迟到的那张回执属于前版的曝光，不影响新版。
        self.complete(cross, *served[cross.name])
        after = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(after["previous"]["完工组数"], 5)
        self.assertEqual(after["完工组数"], 1)
        self.assertEqual(after["previous"]["空手组数"], 2)

    def test_duplicate_completion_retry_is_counted_once(self):
        old, groups, served = self.seed_old_version()
        cross = groups[4]
        first = self.complete(cross, *served[cross.name])
        second = self.complete(cross, *served[cross.name])
        self.assertTrue(first["recorded"])
        self.assertFalse(second["recorded"])
        self.assertEqual(self.catalog.measurements(PUBLISHER, old)["完工组数"], 5)

    def test_invalid_stored_exposure_fails_structurally(self):
        generation = self.seed()
        self.catalog.search(VIEWER, MAIN, observe=True)
        with self.catalog.store.transaction(write=True) as db:
            db.execute("UPDATE impressions SET ids=? WHERE generation=?", (dump([""]), generation))
        with self.assertRaises(BusinessError):
            self.catalog.measurements(PUBLISHER, generation)

    def test_dispatch_sends_liaison_where_most_teams_wait(self):
        old, groups, served = self.seed_old_version()
        new = self.publish_new_version(old)
        cross = groups[4]
        crossed = self.shoot(cross, MAIN, new)
        self.complete(cross, crossed["impression_id"], crossed["items"][0]["id"])
        self.shoot(Actor("新-02", "viewer"), EMPTY_QUERY, new)

        report = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(report["支援版次"], old)
        self.assertIn("2", report["派员理由"])

    def test_dispatch_tie_prefers_small_site_at_risk_of_half_idle(self):
        old = self.seed()
        # 前版 4 个班组、1 个空手（25%）；新版 2 个班组、1 个空手（50%）。
        for index in range(1, 5):
            self.shoot(Actor(f"旧-{index}", "viewer"), EMPTY_QUERY if index == 1 else MAIN, old)
        new = self.publish_new_version(old)
        self.shoot(Actor("新-01", "viewer"), MAIN, new)
        self.shoot(Actor("新-02", "viewer"), EMPTY_QUERY, new)

        report = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(report["previous"]["空手组数"], report["空手组数"])
        self.assertEqual(report["支援版次"], new)
        self.assertIn("占比", report["派员理由"])

    def test_dispatch_full_tie_stays_on_active_version(self):
        old = self.seed()
        for index in range(1, 5):
            self.shoot(Actor(f"旧-{index}", "viewer"), EMPTY_QUERY if index == 1 else MAIN, old)
        new = self.publish_new_version(old)
        for index in range(1, 5):
            self.shoot(Actor(f"新-{index}", "viewer"), EMPTY_QUERY if index == 1 else MAIN, new)

        report = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(report["支援版次"], new)
        self.assertIn("占比相同", report["派员理由"])

    def test_dispatch_reports_previous_version_number_not_label(self):
        old, groups, served = self.seed_old_version()
        new = self.publish_new_version(old)
        cross = groups[4]
        crossed = self.shoot(cross, MAIN, new)
        self.complete(cross, crossed["impression_id"], crossed["items"][0]["id"])
        self.shoot(Actor("新-02", "viewer"), EMPTY_QUERY, new)

        report = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(report["支援版次"], old)
        self.assertIn(str(old), report["派员理由"])


class HandoverLatencyTests(HandoverFixture):
    """4 人并发翻交班汇总，第 95 百分位不超过 120 毫秒。"""

    def test_concurrent_handover_p95_within_budget(self):
        old = self.seed()
        new = self.publish_new_version(old)
        with self.catalog.store.transaction(write=True) as db:
            for generation, groups, empty in ((old, 8, 2), (new, 2, 1)):
                for index in range(1200):
                    group = index % groups
                    ids = [] if group < empty else [f"SG-{index % 7}"]
                    db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                               (f"perf-{generation}-{index}", f"班组-{generation}-{group}",
                                generation, dump(ids)))
                for group in range(empty, groups):
                    impression = f"perf-{generation}-{group}"
                    item = json.loads(db.execute("SELECT ids FROM impressions WHERE id=?",
                                                 (impression,)).fetchone()[0])[0]
                    db.execute("INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                               (impression, item, "completed"))

        def read(_):
            started = time.perf_counter()
            self.catalog.measurements(PUBLISHER, new)
            return (time.perf_counter() - started) * 1000

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(read, range(40)))  # 预热
            samples = []
            for _ in range(10):
                samples.extend(pool.map(read, range(25)))
        samples.sort()
        p95 = samples[int(len(samples) * 0.95)]
        self.assertLessEqual(p95, 120, f"p95={p95:.1f}ms")
