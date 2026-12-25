"""Connection profile storage and concurrent-connection limits."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bridge.connections import ConnectionStore, connection_limit_reached


class ConnectionStoreTests(unittest.TestCase):
    def test_store_roundtrip(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ConnectionStore(Path(temp))
            self.assertEqual([item.key for item in store.list()], ["default"])
            added = store.add("B 学校", "client")
            self.assertTrue((added.home / "connection.json").is_file())
            listed = store.list()
            self.assertEqual([item.label for item in listed], ["默认连接", "B 学校"])
            store.update_role(added, "campus")
            self.assertEqual(store.list()[-1].role, "campus")
            store.remove(added)
            self.assertFalse(added.home.exists())
            self.assertEqual([item.key for item in store.list()], ["default"])

    def test_default_connection_is_not_removable(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ConnectionStore(Path(temp))
            with self.assertRaises(ValueError):
                store.remove(store.default())

    def test_duplicate_labels_are_disambiguated(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ConnectionStore(Path(temp))
            store.add("同一名称", "client")
            duplicate = store.add("同一名称", "campus")
            self.assertEqual(duplicate.label, "同一名称 (2)")


class _Window:
    def __init__(self, role, running=True):
        self.worker = object() if running else None
        self.role = SimpleNamespace(get=lambda value=role: value)


class ConnectionLimitTests(unittest.TestCase):
    def test_client_limit_is_five_concurrent_connections(self):
        target = _Window("client", running=False)
        others = [_Window("client") for _ in range(5)]
        self.assertTrue(
            connection_limit_reached([*others, target], "client", exclude=target)
        )
        others[0].worker = None
        self.assertFalse(
            connection_limit_reached([*others, target], "client", exclude=target)
        )

    def test_campus_limit_is_ten_concurrent_connections(self):
        target = _Window("campus", running=False)
        others = [_Window("campus") for _ in range(10)]
        self.assertTrue(
            connection_limit_reached([*others, target], "campus", exclude=target)
        )
        others[0].worker = None
        self.assertFalse(
            connection_limit_reached([*others, target], "campus", exclude=target)
        )


if __name__ == "__main__":
    unittest.main()
