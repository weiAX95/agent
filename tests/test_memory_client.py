"""Pure memory imports work without optional embeddings/Milvus dependencies."""

import os
from pathlib import Path
import subprocess
import sys
import textwrap
import types
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
BLOCK_OPTIONAL_AND_NETWORK = """
import importlib.abc
import socket
import sys

blocked = {"langchain_huggingface", "pymilvus"}
attempts = []

class BlockOptional(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in blocked:
            attempts.append(fullname)
            raise ModuleNotFoundError("optional dependency disabled: " + fullname, name=fullname)

sys.meta_path.insert(0, BlockOptional())

def no_network(*args, **kwargs):
    raise AssertionError("offline memory regression must not access the network")

socket.create_connection = no_network
socket.socket.connect = no_network
socket.socket.connect_ex = no_network
"""


class MemoryClientOptionalDependencyTests(unittest.TestCase):
    def run_isolated(self, source):
        environment = os.environ.copy()
        environment.update({
            "PYTHONPATH": str(ROOT),
            "DATABASE_URL": "sqlite+aiosqlite:///:memory:",
            "JWT_SIGNING_KEY": "offline-test-only-key-never-use-in-production",
            "JWT_VERIFYING_KEY": "offline-test-only-key-never-use-in-production",
            "JWT_ISSUER": "offline-tests", "JWT_AUDIENCE": "offline-tests",
            "OPENAI_API_KEY": "offline-test-only", "OPENAI_MODEL": "offline-model",
            "OPENAI_BASE_URL": "https://not-used.invalid/v1", "MODEL_UPSTREAMS_JSON": "",
        })
        child = subprocess.run(
            [sys.executable, "-c", BLOCK_OPTIONAL_AND_NETWORK + textwrap.dedent(source)],
            cwd=ROOT, env=environment, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 0, (child.stdout + child.stderr)[-2500:])

    def test_client_and_context_import_without_loading_optional_resources(self):
        self.run_isolated("""
            from src.agent.memory import client as memory
            from src.agent.memory import context

            assert callable(context._prepare_chat)
            assert isinstance(memory.client, memory._DeferredResource)
            assert isinstance(memory.embed_model, memory._DeferredResource)
            assert vars(memory.client)["_factory"] is memory.get_client
            assert vars(memory.embed_model)["_factory"] is memory.get_embed_model
            assert memory.get_client.cache_info().currsize == 0
            assert memory.get_embed_model.cache_info().currsize == 0
            memory.close_memory_resources()
            assert attempts == [], attempts
            assert not blocked.intersection(sys.modules)
        """)

    def test_factories_explicitly_fail_when_their_optional_dependencies_are_missing(self):
        self.run_isolated("""
            from src.agent.memory import client as memory

            assert attempts == []
            for factory, dependency in ((memory.get_embed_model, "langchain_huggingface"),
                                        (memory.get_client, "pymilvus")):
                count = len(attempts)
                try:
                    factory()
                except ModuleNotFoundError as error:
                    assert error.name == dependency, error
                else:
                    raise AssertionError("missing optional dependency must not yield a fake resource")
                assert attempts[count:] == [dependency], attempts
                assert memory.get_client.cache_info().currsize == 0
                assert memory.get_embed_model.cache_info().currsize == 0
        """)

    def test_unified_components_run_without_optional_resources_and_keep_pending_cases(self):
        self.run_isolated("""
            from tools import unified_eval

            result = unified_eval.run(unified_eval.load_catalog())
            report = unified_eval.report(result)
            counts = report["domains"].values()
            assert sum(domain["pass"] for domain in counts) == 56
            assert sum(domain["not_run"] for domain in counts) == 24
            assert sum(domain["fail"] for domain in counts) == 0
            assert report["quality_baseline"] is False
            assert attempts == [], attempts
            assert not blocked.intersection(sys.modules)
            from src.agent.memory import client as memory
            assert memory.get_client.cache_info().currsize == 0
            assert memory.get_embed_model.cache_info().currsize == 0
        """)


class MemoryClientColdReopenTests(unittest.TestCase):
    def setUp(self):
        from src.agent.memory import client as memory
        self.memory = memory
        memory.get_client.cache_clear()
        self.addCleanup(memory.get_client.cache_clear)

    def fake_released_client(self, fail_load=False):
        loaded = set()
        records = [{"id": "memory-one", "user_id": "fixture-owner",
                    "memory_key": "user_name", "memory": "fictional name"}]

        def load(collection_name, **_kwargs):
            if fail_load:
                raise RuntimeError("memory collection load failed")
            loaded.add(collection_name)

        def query(*, collection_name, **_kwargs):
            if collection_name not in loaded:
                raise RuntimeError("collection released: call load_collection before query")
            return records

        return types.SimpleNamespace(
            has_collection=Mock(return_value=True), load_collection=Mock(side_effect=load),
            query=Mock(side_effect=query), close=Mock(), create_collection=Mock(
                side_effect=AssertionError("existing collection must not be recreated")),
        ), records

    def test_cold_reopen_loads_existing_memory_before_first_query(self):
        client, records = self.fake_released_client()
        module = types.ModuleType("pymilvus")
        module.MilvusClient = Mock(return_value=client)
        with patch.dict(sys.modules, {"pymilvus": module}):
            self.assertIs(self.memory.get_client(), client)
            from src.agent.memory.store import _get_memories_by_keys
            self.assertEqual(_get_memories_by_keys("fixture-owner", ["user_name"]), records)
        client.create_collection.assert_not_called()
        client.close.assert_not_called()

    def test_failed_memory_load_closes_new_client_and_does_not_cache_it(self):
        client, _records = self.fake_released_client(fail_load=True)
        module = types.ModuleType("pymilvus")
        module.MilvusClient = Mock(return_value=client)
        with patch.dict(sys.modules, {"pymilvus": module}):
            with self.assertRaisesRegex(RuntimeError, "memory collection load failed"):
                self.memory.get_client()
        client.close.assert_called_once()
        self.assertEqual(self.memory.get_client.cache_info().currsize, 0)

    def test_lite_path_is_passed_to_client_without_setting_the_sdk_server_uri(self):
        client, _ = self.fake_released_client()
        module = types.ModuleType("pymilvus")
        module.MilvusClient = Mock(return_value=client)
        with patch.dict(os.environ, {"MILVUS_LITE_PATH": "/tmp/example.db"}, clear=True), \
                patch.dict(sys.modules, {"pymilvus": module}):
            self.memory.get_client()
            self.assertNotIn("MILVUS_URI", os.environ)
        module.MilvusClient.assert_called_once_with(uri="/tmp/example.db", db_name="default")

    def test_ambiguous_or_invalid_lite_paths_do_not_connect(self):
        module = types.ModuleType("pymilvus")
        module.MilvusClient = Mock()
        for settings in ({"MILVUS_URI": "http://localhost:19530", "MILVUS_LITE_PATH": "/tmp/local.db"},
                         {"MILVUS_LITE_PATH": "/tmp/no-suffix"},
                         {"MILVUS_LITE_PATH": "https://example.invalid/remote.db"}):
            with self.subTest(settings=settings), patch.dict(os.environ, settings, clear=True), \
                    patch.dict(sys.modules, {"pymilvus": module}):
                with self.assertRaises(ValueError):
                    self.memory.get_client()
        module.MilvusClient.assert_not_called()


if __name__ == "__main__":
    unittest.main()
