import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from src.agent import knowledge_store as store


class RetrievalBoundsTests(unittest.TestCase):
    def test_cold_reopen_loads_existing_knowledge_before_vector_search(self):
        loaded = set()

        def load(collection_name, **_kwargs):
            loaded.add(collection_name)

        def search(*, collection_name, **_kwargs):
            if collection_name not in loaded:
                raise RuntimeError('collection released: call load_collection before search')
            return [[{'id': 'chunk-one', 'distance': .9, 'entity': {
                'document_id': 'document-one', 'revision': 'revision-one',
                'filename': 'fixture.md', 'page': 1, 'text': 'fictional evidence',
            }}]]

        client = SimpleNamespace(has_collection=Mock(return_value=True),
                                 load_collection=Mock(side_effect=load), search=Mock(side_effect=search),
                                 create_collection=Mock(side_effect=AssertionError('must not recreate')))
        trace_token = store.last_retrieval.set(None)
        try:
            with patch('src.agent.memory.client.get_client', return_value=client), \
                 patch.object(store, 'get_embed_model', return_value=SimpleNamespace(embed_query=lambda _query: [0.])), \
                 patch.object(store, '_active_revisions', return_value={'document-one': ('revision-one', 'fixture.md')}):
                hits = store._search_vector_chunks('fictional question', limit=1)
        finally:
            store.last_retrieval.reset(trace_token)
        self.assertEqual([hit['chunk_id'] for hit in hits], ['chunk-one'])
        client.has_collection.assert_called_once()
        client.load_collection.assert_called_once()
        client.create_collection.assert_not_called()

    def test_missing_knowledge_collection_is_not_created_during_read(self):
        client = SimpleNamespace(has_collection=Mock(return_value=False),
                                 load_collection=Mock(side_effect=AssertionError('missing collection must not be loaded')),
                                 create_collection=Mock(side_effect=AssertionError('read must not create collection')),
                                 search=Mock(side_effect=AssertionError('missing collection must not be searched')))
        with patch('src.agent.memory.client.get_client', return_value=client), \
             patch.object(store, 'get_embed_model', side_effect=AssertionError('no embedding needed')):
            self.assertEqual(store._search_vector_chunks('fictional question', limit=1), [])
        client.create_collection.assert_not_called()
        client.load_collection.assert_not_called()
        client.search.assert_not_called()

    def test_failed_knowledge_load_can_retry_on_the_shared_client(self):
        client = Mock()
        client.has_collection.return_value = True
        client.load_collection.side_effect = [RuntimeError('load failed'), None]
        with patch('src.agent.memory.client.get_client', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'load failed'):
                store.delete_document_chunks('doc')
            client.delete.assert_not_called()
            store.delete_document_chunks('doc')
        client.delete.assert_called_once()
        client.close.assert_not_called()

    def test_rerank_orders_candidates_without_dropping_metadata(self):
        from src.agent.rag import rerank as rerank_module

        candidates = [{'chunk_id': 'a', 'text': 'first'},
                      {'chunk_id': 'b', 'text': 'second'}]
        model = SimpleNamespace(compute_score=lambda pairs: [0.2, 0.9])
        with patch.object(rerank_module, 'get_reranker', return_value=model):
            result = rerank_module.rerank('query', candidates, top_n=1)
        self.assertEqual(result[0]['chunk_id'], 'b')
        self.assertEqual(result[0]['rerank_score'], 0.9)
        self.assertEqual(result[0]['text'], 'second')

    def test_rerank_accepts_scalar_or_singleton_sequence_score(self):
        from src.agent.rag import rerank as rerank_module

        candidate = {'chunk_id': 'one', 'text': 'evidence'}
        for score in (0.75, [0.75]):
            with self.subTest(score=score), patch.object(
                rerank_module, 'get_reranker',
                return_value=SimpleNamespace(compute_score=lambda _pairs: score),
            ):
                result = rerank_module.rerank('query', [candidate], top_n=1)
            self.assertEqual(result[0]['rerank_score'], 0.75)

    def test_rerank_rejects_score_count_mismatch(self):
        from src.agent.rag import rerank as rerank_module

        candidates = [{'text': 'first'}, {'text': 'second'}]
        with patch.object(
            rerank_module, 'get_reranker',
            return_value=SimpleNamespace(compute_score=lambda _pairs: [0.5]),
        ), self.assertRaisesRegex(ValueError, '评分数量'):
            rerank_module.rerank('query', candidates, top_n=2)

    def test_enabled_rerank_uses_expanded_candidates_and_keeps_output_limit(self):
        candidate = {'document_id': 'live', 'revision': 'new', 'chunk_id': 'one',
                     'page': 1, 'text': '有效事实', 'title': 'doc', 'score': .8}
        rerank_module = types.ModuleType('src.agent.rag.rerank')
        rerank_module.rerank = lambda query, candidates, top_n: candidates[:top_n]
        with patch.dict(os.environ, {'KNOWLEDGE_RERANK_ENABLED': '1',
                                     'KNOWLEDGE_RETRIEVAL_MODE': 'vector',
                                     'KNOWLEDGE_EXPAND_NEIGHBORS': '0'}), \
             patch.dict(sys.modules, {'src.agent.rag.rerank': rerank_module}), \
             patch.object(store, '_search_vector_chunks', return_value=[candidate] * 30) as search:
            hits = store.search_knowledge_chunks('问题', limit=5)
        search.assert_called_once_with('问题', 30, None)
        self.assertEqual(len(hits), 5)
        self.assertEqual(store.last_retrieval.get()['rerank_candidates'], 30)

    def test_expands_window_to_1000_filters_old_revisions_and_reports_work(self):
        valid = {'entity':{'document_id':'live','revision':'new','chunk_index':900,'filename':'doc',
                 'page':1,'text':'有效事实'},'id':'live-chunk','distance':.8}
        stale = {'entity':{'document_id':'live','revision':'old','chunk_index':0,'filename':'doc',
                 'page':1,'text':'旧事实'},'id':'old-chunk','distance':.9}
        class Client:
            def has_collection(self,*args,**kwargs):return True
            def load_collection(self,*args,**kwargs):pass
            def search(self, *, limit, **kwargs):
                hits = [stale]*limit
                if limit == 1000:hits[900] = valid
                return [hits]
        with patch.dict(os.environ,{'KNOWLEDGE_RETRIEVAL_MODE':'vector','KNOWLEDGE_EXPAND_NEIGHBORS':'0'}), \
             patch.object(store,'get_client',return_value=Client()), \
             patch.object(store,'get_embed_model',return_value=SimpleNamespace(embed_query=lambda q:[0.])), \
             patch.object(store,'_active_revisions',return_value={'live':('new','doc')}):
            hits=store.search_knowledge_chunks('问题')
        self.assertEqual([h['text'] for h in hits],['有效事实'])
        trace=store.last_retrieval.get()
        self.assertEqual(trace['windows'],[25,125,625,1000])
        self.assertEqual(trace['inactive_filtered'],1774)
        self.assertEqual(trace['returned'],1)

    def test_invalid_limit_is_rejected_before_any_resource_initialization(self):
        with patch.object(store,'get_client',side_effect=AssertionError('should stay offline')):
            with self.assertRaises(ValueError):store.search_knowledge_chunks('q',limit=0)

    def test_hybrid_can_recover_via_live_sql_candidates_when_vector_window_is_full(self):
        stale={'entity':{'document_id':'live','revision':'old','page':1,'text':'旧事实'},
               'id':'old','distance':.9}
        client=SimpleNamespace(has_collection=lambda *a,**k:True,
                               load_collection=Mock(),
                               search=lambda **k:[[stale]*k['limit']])
        lexical=[{'document_id':'live','revision':'new','chunk_id':'new','page':1,
                  'text':'预约需要两天','title':'doc','score':None}]
        with patch.dict(os.environ,{'KNOWLEDGE_RETRIEVAL_MODE':'hybrid','KNOWLEDGE_EXPAND_NEIGHBORS':'0'}), \
             patch.object(store,'get_client',return_value=client), \
             patch.object(store,'get_embed_model',return_value=SimpleNamespace(embed_query=lambda q:[0.])), \
             patch.object(store,'_active_revisions',return_value={'live':('new','doc')}), \
             patch('src.agent.knowledge_catalog.lexical_candidates',return_value=lexical):
            hits=store.search_knowledge_chunks('预约')
        self.assertEqual(hits[0]['chunk_id'],'new')
        self.assertTrue(store.last_retrieval.get()['vector_incomplete'])
