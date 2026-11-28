"""Offline workflow tests. Run with both repositories and their normal requirements installed."""
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

SORTER = Path(__file__).resolve().parents[1]
ADAPTER = SORTER / ".github/scripts/data_manager_dry_run.py"
MANAGER = SORTER.parent / "shopify-data-manager"
if (SORTER / "data-manager").is_dir():
    MANAGER = SORTER / "data-manager"

BASE, CHILD, SECOND = (f"gid://shopify/Collection/{n}" for n in (10, 11, 12))


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


class SimulatedShop:
    """The adapter, ranker and Data Manager planner run normally. All remote I/O ends here."""

    def __init__(self, root, scenario, settings):
        self.root = root
        self.settings = settings
        self.client = self
        self.scenario = scenario
        self.events = []
        self.metadata = {r["id"]: r for r in read_rows(root / "collections.jsonl")}
        self.product_rows = read_rows(root / "catalog.jsonl")
        self.orders = {cid: [r["__parentId"] for r in self.product_rows if r["id"] == cid]
                       for cid in self.metadata}
        self.changes = 0
        self.stale_order = None
        self.stale_reads = 0

    def close(self):
        pass

    def change_membership(self, *, remove=False):
        child = self.orders[CHILD]
        if remove:
            child.pop()
            self.metadata[CHILD]["productsCount"]["count"] = len(child)
        else:
            replacement = next(pid for pid in self.orders[BASE] if pid not in child)
            child[-1] = replacement
        self.changes += 1
        self.events.append("membership changed")

    def execute(self, query, variables=None):
        if "collections(first:" in query:
            if self.scenario == "membership-changes-at-write" and not self.changes:
                self.change_membership(remove=True)
            if self.scenario == "order-changes-before-write" and "second run" in self.events and not self.changes:
                order = self.orders[BASE]
                order[0], order[1] = order[1], order[0]
                self.changes += 1
                self.events.append("same-membership order change")
            ids = ["gid://shopify/Collection/" + n for n in re.findall(r'id:(\d+)', query)]
            return {"collections": {"edges": [{"node": self.metadata[cid]} for cid in ids]}}
        if "query CollectionOrder" in query:
            cid = variables["id"]
            start = int(variables["after"] or 0)
            end = start + 250
            order = self.orders[cid]
            if cid == BASE and self.stale_reads:
                order = self.stale_order
                if not start:
                    self.events.append("stale order read")
                if end >= len(order):
                    self.stale_reads -= 1
            self.events.append("read " + cid)
            return {"collection": {"sortOrder": self.metadata[cid]["sortOrder"], "products": {
                "edges": [{"node": {"id": pid}} for pid in order[start:end]],
                "pageInfo": {"hasNextPage": end < len(order), "endCursor": str(end)}}}}
        if "query ResourceContexts" in query:
            self.events.append("resource lookup")
            return {"nodes": [{"id": pid, "__typename": "Product"} for pid in variables["ids"]]}
        if "query IntrospectInput" in query:
            fields = [{"name": "newPosition", "type": {"kind": "SCALAR", "name": "UnsignedInt64"}}]
            return {"__type": {"inputFields": fields if variables["name"] == "MoveInput" else []}}
        raise AssertionError("Unexpected GraphQL request")

    def run_query(self, path):
        folder = self.settings.root_dir / "export"
        folder.mkdir()
        result = folder / "result.jsonl"
        if path.name == "orders.graphql":
            self.events.append("export orders")
            if self.scenario == "orders-timeout":
                import httpx
                raise httpx.ReadTimeout("private export details")
            result.write_bytes((self.root / "history.jsonl").read_bytes())
        else:
            number = re.search(r'collection_id:(\d+)', path.read_text())[1]
            self.events.append("export " + number)
            if number == "10" and self.scenario == "count-change" and not self.changes:
                self.change_membership(remove=True)
            rows = [r for r in self.product_rows if r["id"] != CHILD]
            rows.extend({"id": CHILD, "__parentId": pid} for pid in self.orders[CHILD])
            result.write_text("".join(json.dumps(row) + "\n" for row in rows))
            if number == "10" and (self.scenario == "repeat" or self.scenario == "before" and not self.changes):
                self.change_membership()
        operation = {"status": "COMPLETED", "fileSize": result.stat().st_size, "url": "synthetic"}
        (folder / "manifest_test.json").write_text(json.dumps({
            "status": "COMPLETED", "result": result.name, "operation": operation}))
        return folder

    def run_mutation(self, spec, definition, variables, result, identifier):
        from app.shopify.bulk import MutationResult
        rows = read_rows(variables)
        if self.scenario in ("stale-once", "stale-twice") and self.stale_order is None:
            self.stale_order = self.orders[BASE].copy()
            self.stale_reads = 1 if self.scenario == "stale-once" else 2
        for row in rows:
            cid = row["id"]
            assert self.metadata[cid]["sortOrder"] == "MANUAL"
            self.events.append("write " + cid)
            order = self.orders[cid]
            for move in row["moves"]:
                order.remove(move["id"])
                order.insert(int(move["newPosition"]), move["id"])
        if self.scenario == "after-twice" or (not self.changes and self.scenario in ("after", "conflict")):
            self.change_membership(remove=True)
            if self.scenario == "conflict":
                order = self.orders[CHILD]
                order[:2] = reversed(order[:2])
        result.write_text("".join(json.dumps({"data": {spec.response_field: {
            "job": {"id": str(i)}, "userErrors": []}}}) + "\n" for i in range(len(rows))))
        errors = ["private Shopify mutation details"] if self.scenario == "mutation-error" else []
        return MutationResult(identifier, "COMPLETED", result, {"url": "synthetic"}, errors)


def simulate(root, scenario):
    import importlib.util
    from app.shopify.bulk import BulkManager
    spec = importlib.util.spec_from_file_location("workflow_adapter", ADAPTER)
    adapter = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = adapter
    spec.loader.exec_module(adapter)
    shop = SimulatedShop(root, scenario, SimpleNamespace(root_dir=root))
    shop.extract_job_ids = BulkManager.extract_job_ids
    mode = "dry-run" if scenario == "preview" else "apply-all"
    with patch.object(adapter, "ShopifyClient", return_value=shop), patch.object(
            adapter, "BulkManager", return_value=shop), patch.object(
            adapter, "sleep"), patch.object(sys, "argv", ["workflow", mode, str(root)]):
        try:
            adapter.main()
            if scenario in ("already-sorted", "order-changes-before-write"):
                shop.events.append("second run")
                adapter.main()
        finally:
            (root / "observed.json").write_text(json.dumps([shop.events, shop.orders]))


@unittest.skipUnless((MANAGER / "app/shopify/bulk.py").is_file(), "requires the Data Manager checkout")
class RecoveryTests(unittest.TestCase):
    def exercise(self, scenario, success=True):
        from test_sorting import snapshot, write_rows
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        c, p, o = snapshot(root, 253)
        collections = [dict(row, sortOrder="MANUAL") for row in read_rows(c)]
        if scenario == "nonmanual":
            collections[0]["sortOrder"] = "BEST_SELLING"
        write_rows(root / "collections.jsonl", collections)
        p.rename(root / "catalog.jsonl")
        o.rename(root / "history.jsonl")
        (root / "config").mkdir()
        (root / "config/scoring.json").write_bytes((SORTER / "config/scoring.example.json").read_bytes())
        (root / "config/base_collections.json").write_text('{"base_collections":[10,12]}')
        (root / "collections.graphql").write_text("{ collections { edges { node { id } } } }")
        (root / "products.graphql").write_text('{ products(query: "collection_id:10") { edges { node { id } } } }')
        subprocess.run([sys.executable, str(SORTER / "automation.py"), "select", str(root)], check=True)
        env = dict(os.environ, PYTHONPATH=str(MANAGER), GITHUB_STEP_SUMMARY=str(root / "summary"))
        result = subprocess.run([sys.executable, __file__, str(root), scenario], env=env,
                                cwd=root, capture_output=True, text=True)
        if success:
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0)
        observed = root / "observed.json"
        self.assertTrue(observed.exists(), result.stderr)
        events, live = json.loads(observed.read_text())
        repeated = scenario in ("already-sorted", "order-changes-before-write")
        self.assertEqual(events.count("export orders"), 2 if repeated else 1)
        if success and scenario != "preview":
            for directory in (root / "bases").iterdir():
                orders = json.loads((directory / "plan.json").read_text())["orders"]
                for cid, expected in orders.items():
                    self.assertEqual(live[cid], expected)
        self.summary = (root / "summary").read_text()
        return events, result.stderr

    def test_before_write_reranks_only_changed_family(self):
        events, _ = self.exercise("before")
        self.assertEqual([e for e in events if e.startswith("export")],
                         ["export orders", "export 10", "export 10", "export 12"])
        self.assertLess(events.index("export 10", events.index("export 10") + 1), events.index("write " + BASE))

    def test_stale_collection_count_refreshes_before_first_write(self):
        events, _ = self.exercise("count-change")
        self.assertEqual(events.count("export 10"), 2)
        self.assertEqual(events.count("export 12"), 1)
        self.assertLess(events.index("export 10", events.index("export 10") + 1), events.index("write " + BASE))

    def test_repeated_live_run_verifies_without_writing_matching_orders(self):
        events, _ = self.exercise("already-sorted")
        self.assertFalse(any(e.startswith("write") for e in events[events.index("second run"):]))

    def test_after_write_reads_order_before_refresh_and_finishes(self):
        events, _ = self.exercise("after")
        start = events.index("membership changed")
        self.assertIn("write " + BASE, events[:start])
        end = events.index("export 10", start)
        self.assertGreaterEqual(events[start:end].count("read " + CHILD), 2)
        self.assertFalse(any(e.startswith("write") for e in events[start:end]))
        self.assertEqual(events.count("export 12"), 1)

    def test_membership_change_found_during_live_planning_refreshes_before_writing(self):
        events, _ = self.exercise("membership-changes-at-write")
        self.assertEqual(events.count("export 10"), 2)
        refreshed = events.index("export 10", events.index("membership changed"))
        self.assertFalse(any(e.startswith("write ") for e in events[:refreshed]))

    def test_write_is_planned_from_the_verified_order_after_a_same_membership_change(self):
        events, _ = self.exercise("order-changes-before-write")
        after_change = events[events.index("same-membership order change"):]
        self.assertEqual([e for e in after_change if e.startswith("write ")], ["write " + BASE])
        self.assertNotIn("resource lookup", after_change[:after_change.index("write " + BASE)])

    def test_stale_post_write_order_is_rechecked_without_replaying_the_batch(self):
        events, _ = self.exercise("stale-once")
        read = events.index("stale order read")
        self.assertEqual(events.count("stale order read"), 1)
        self.assertIn("write " + BASE, events[:read])
        next_write = next(i for i in range(read, len(events)) if events[i].startswith("write "))
        self.assertGreaterEqual(events[read:next_write].count("read " + BASE), 4)
        self.assertIn("Order verification rechecks: 1", self.summary)

    def test_persistent_post_write_mismatch_stops_after_one_recheck(self):
        events, _ = self.exercise("stale-twice", False)
        self.assertEqual(events.count("stale order read"), 2)
        self.assertFalse(any(e.startswith("write ") for e in events[events.index("stale order read"):]))
        self.assertNotIn("export 12", events)
        self.assertIn("rechecking the order", self.summary)
        self.assertIn("Batch 1 of 2 in this family", self.summary)
        self.assertIn("Shopify order differs from previously applied positions", self.summary)
        self.assertNotIn(BASE, self.summary)

    def test_conflicting_post_write_order_stops_before_next_family(self):
        events, error = self.exercise("conflict", False)
        self.assertIn("differs from previously applied positions", error)
        self.assertNotIn("export 12", events)
        self.assertFalse(any(e.startswith("write") for e in events[events.index("membership changed"):]))

    def test_second_post_write_change_stops_after_readback(self):
        events, error = self.exercise("after-twice", False)
        self.assertIn("MembershipChanged", error)
        self.assertNotIn("export 12", events)
        self.assertEqual(events.count("membership changed"), 2)
        end = len(events) - events[::-1].index("membership changed")
        self.assertIn("read " + CHILD, events[end:])

    def test_manual_child_of_nonmanual_base_is_reordered(self):
        events, _ = self.exercise("nonmanual")
        self.assertIn("write " + CHILD, events)
        self.assertNotIn("write " + BASE, events)

    def test_pre_write_retry_is_bounded(self):
        events, error = self.exercise("repeat", False)
        self.assertIn("MembershipChanged", error)
        self.assertEqual(events.count("export 10"), 2)
        self.assertFalse(any(e.startswith("write") for e in events))

    def test_order_export_timeout_has_a_safe_summary(self):
        events, _ = self.exercise("orders-timeout", False)
        self.assertIn("exporting the shared order history", self.summary)
        self.assertIn("An HTTP request timed out", self.summary)
        self.assertIn("Completed 0 of 2 eligible families", self.summary)
        self.assertNotIn("attempted", self.summary)
        self.assertNotIn("private export details", self.summary)
        self.assertEqual(events, ["export orders"])

    def test_mutation_error_stops_without_replay(self):
        events, error = self.exercise("mutation-error", False)
        self.assertIn("Shopify rejected", error)
        self.assertIn("submitting a reorder batch", self.summary)
        self.assertIn("Some moves may already be visible", self.summary)
        self.assertNotIn("private Shopify mutation details", self.summary)
        self.assertNotIn(BASE, self.summary)
        self.assertEqual(events.count("export 10"), 1)
        self.assertNotIn("export 12", events)

    def test_full_preview_does_not_write(self):
        events, _ = self.exercise("preview")
        self.assertEqual(events.count("export 12"), 1)
        self.assertFalse(any(e.startswith("write") for e in events))


if __name__ == "__main__":
    simulate(Path(sys.argv[1]), sys.argv[2])
