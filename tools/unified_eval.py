"""Versioned synthetic evaluation catalogue and honest, per-domain reports.

Offline component adapters execute production pure functions with fictional inputs.
Cases needing a service boundary remain not_run until independent observations exist.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import contextlib
import hashlib
import io
import json
import os
import re
import sys
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools import rag_eval
from tools.feedback_loop import _write

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / 'evals/unified/manifest.json'
COUNTS = {'chat_memory': 32, 'knowledge_answer': 16, 'api_session': 16,
          'model_gateway': 8, 'knowledge_lifecycle': 8}
REVIEWS = {'unreviewed', 'correct', 'error', 'insufficient'}
COMPONENT_ACTIONS = {'recall_gate', 'memory_recall', 'memory_write', 'knowledge_route',
                     'citation_check', 'gateway_fault'}
ACTION_SUITES = {
    'recall_gate':'chat_memory', 'memory_recall':'chat_memory',
    'memory_write':'chat_memory', 'graph_turns':'chat_memory',
    'knowledge_route':'knowledge_answer', 'citation_check':'knowledge_answer',
    'grounded_answer':'knowledge_answer', 'tool_boundary':'knowledge_answer',
    'auth_session':'api_session', 'session_ownership':'api_session',
    'idempotency':'api_session', 'sse_contract':'api_session',
    'gateway_fault':'model_gateway', 'document_lifecycle':'knowledge_lifecycle',
}
EXPECTED_FIELDS = {
    'recall_gate': {'route'}, 'memory_recall': {'memory_keys','retrieved_ids','cross_user_hits'},
    'memory_write': {'write_action','target_id','write_count','cross_user_hits'},
    'graph_turns': {'session_id','status','write_count','cross_user_hits'},
    'knowledge_route': {'route'}, 'citation_check': {'citation_valid'},
    'grounded_answer': {'abstain','evidence_documents'},
    'tool_boundary': {'status','web_fallback','cross_user_hits'},
    'auth_session': {'http_status','cross_user_hits'},
    'session_ownership': {'http_status','cross_user_hits'},
    'idempotency': {'http_status','write_count'},
    'sse_contract': {'status','event_order','write_count'},
    'gateway_fault': {'error_code','max_retries','duplicate_writes'},
    'document_lifecycle': {'http_status','visible','revision','cross_user_hits'},
}


def _validate_expected(case: dict, fixtures: dict) -> None:
    case_id, action, expected = case['case_id'], case['action'], case['expected']
    if not isinstance(expected, dict) or not expected or set(expected) - EXPECTED_FIELDS[action]:
        raise ValueError(f'{case_id}: invalid expected fields')
    if action != 'graph_turns' and set(expected) != EXPECTED_FIELDS[action]:
        raise ValueError(f'{case_id}: missing expected fields')
    if action == 'graph_turns' and not {'session_id','cross_user_hits'} <= set(expected) and not {'session_id','status','write_count'} <= set(expected):
        raise ValueError(f'{case_id}: incomplete graph expectation')
    for name, value in expected.items():
        if name in {'cross_user_hits','write_count','duplicate_writes','max_retries','http_status'}:
            if type(value) is not int or value < 0 or (name == 'http_status' and not 100 <= value <= 599):
                raise ValueError(f'{case_id}: invalid {name}')
        elif name in {'visible','citation_valid','abstain','web_fallback'}:
            if type(value) is not bool:
                raise ValueError(f'{case_id}: invalid {name}')
        elif name in {'memory_keys','retrieved_ids','evidence_documents','event_order'}:
            if not isinstance(value, list) or any(not isinstance(v, str) or not v for v in value):
                raise ValueError(f'{case_id}: invalid {name}')
        elif name in {'route','write_action','status','error_code','session_id','revision','target_id'}:
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f'{case_id}: invalid {name}')
    if expected.get('route') not in ({'skip','recall'} if action == 'recall_gate' else {'knowledge','agent'} if action == 'knowledge_route' else {None}):
        raise ValueError(f'{case_id}: invalid route')
    if 'write_action' in expected and expected['write_action'] not in {'insert','replace','none','error'}:
        raise ValueError(f'{case_id}: invalid write action')
    if 'status' in expected and expected['status'] not in {'done','stopped','error'}:
        raise ValueError(f'{case_id}: invalid status')
    if 'memory_keys' in expected and expected['memory_keys'] != case['stimulus'].get('memory_keys'):
        raise ValueError(f'{case_id}: expected memory keys differ from input')
    if 'retrieved_ids' in expected:
        ids = {m['id'] for m in fixtures[case['fixture_id']]['memories']}
        if not set(expected['retrieved_ids']) <= ids:
            raise ValueError(f'{case_id}: unknown fixture memory ID')
    if 'target_id' in expected and expected['target_id'] is not None:
        ids = {m['id'] for m in fixtures[case['fixture_id']]['memories']}
        if expected['target_id'] not in ids:
            raise ValueError(f'{case_id}: unknown fixture target ID')
    if 'evidence_documents' in expected:
        documents = set(fixtures[case['fixture_id']]['documents'])
        if not set(expected['evidence_documents']) <= documents:
            raise ValueError(f'{case_id}: unknown evidence document')


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: Path) -> dict:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path}: expected JSON object')
    return value


def load_catalog(manifest_path: Path = MANIFEST) -> dict:
    """Validate the complete 104-case catalogue without contacting services."""
    manifest_path = manifest_path.resolve()
    manifest = _json(manifest_path)
    if manifest.get('schema_version') != 1:
        raise ValueError('unsupported manifest version')
    files = {}
    for key in ('rag', 'dataset', 'fixtures'):
        entry = manifest.get(key)
        if not isinstance(entry, dict) or not isinstance(entry.get('path'), str):
            raise ValueError(f'missing {key} manifest entry')
        path = (manifest_path.parent / entry['path']).resolve()
        if not path.is_relative_to(ROOT.resolve()) or not path.is_file():
            raise ValueError(f'{key} path must be an existing project file')
        if _sha(path) != entry.get('sha256'):
            raise ValueError(f'{key} SHA-256 mismatch')
        files[key] = path
    rag = rag_eval.load_dataset(files['rag'])
    data, fixture_data = _json(files['dataset']), _json(files['fixtures'])
    fixtures = fixture_data.get('fixtures')
    if data.get('schema_version') != 1 or data.get('fixture_source') != 'fictional':
        raise ValueError('new cases must use fictional schema v1')
    if fixture_data.get('schema_version') != 1 or not isinstance(fixtures, dict):
        raise ValueError('invalid fixture registry')
    if any(not isinstance(item, dict) or item.get('source') != 'fictional'
           for item in fixtures.values()):
        raise ValueError('all fixtures must be fictional')
    cases = data.get('cases')
    if not isinstance(cases, list) or len(cases) != 80:
        raise ValueError('expected exactly 80 new cases')
    ids = {case['case_id'] for case in rag['cases']}
    counts = Counter()
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError('case must be an object')
        case_id = case.get('case_id')
        if not isinstance(case_id, str) or not re.fullmatch(r'(CM|KA|AS|MG|KL)-\d{2}', case_id) or case_id in ids:
            raise ValueError(f'duplicate/invalid case ID: {case_id}')
        ids.add(case_id)
        suite = case.get('suite')
        counts[suite] += 1
        if suite not in COUNTS or case.get('fixture_id') not in fixtures:
            raise ValueError(f'{case_id}: unknown suite or fixture')
        if not case_id.startswith({'chat_memory':'CM', 'knowledge_answer':'KA',
                'api_session':'AS', 'model_gateway':'MG',
                'knowledge_lifecycle':'KL'}[suite] + '-'):
            raise ValueError(f'{case_id}: case ID and suite differ')
        action = case.get('action')
        if ACTION_SUITES.get(action) != suite or case['fixture_id'] != {
            'chat_memory':'chat-v1', 'knowledge_answer':'knowledge-v1',
            'api_session':'api-v1', 'model_gateway':'gateway-v1',
            'knowledge_lifecycle':'lifecycle-v1'}[suite]:
            raise ValueError(f'{case_id}: action or fixture does not match suite')
        if not isinstance(case.get('stimulus'), dict) or not case['stimulus']:
            raise ValueError(f'{case_id}: stimulus required')
        if (not isinstance(case.get('scenario'), str) or not case['scenario']
                or not isinstance(case.get('review_rubric'), str) or not case['review_rubric']):
            raise ValueError(f'{case_id}: scenario and review rubric required')
        steps = case.get('steps')
        if (not isinstance(steps, list) or not steps or
                any(not isinstance(s, dict) or s.get('action') != case.get('action')
                    or s.get('input') != case.get('stimulus') for s in steps)):
            raise ValueError(f'{case_id}: steps must describe the stimulus')
        _validate_expected(case, fixtures)
        if not isinstance(case.get('tags'), list) or not case['tags']:
            raise ValueError(f'{case_id}: tags required')
    if counts != Counter(COUNTS) or len(rag['cases']) != 24 or len(ids) != 104:
        raise ValueError(f'incorrect coverage: {dict(counts)}, RAG={len(rag["cases"])}')
    return {'manifest_sha256': _sha(manifest_path), 'dataset_sha256': _sha(files['dataset']),
            'rag_sha256': _sha(files['rag']), 'cases': cases,
            'rag_count': len(rag['cases']), 'fixtures': fixtures}


def component_observation(case: dict, fixtures: dict) -> dict | None:
    """Call production pure functions; never infer an answer from expected labels."""
    action, stimulus = case['action'], case['stimulus']
    if case['suite'] == 'api_session':
        return asyncio.run(_api_observation(case))
    if action not in COMPONENT_ACTIONS:
        return None
    if action == 'recall_gate':
        from src.agent.memory.decisions import should_recall_memory
        return {'route': 'recall' if should_recall_memory(stimulus['message']) else 'skip'}
    if action == 'memory_recall':
        from src.agent.memory import context
        memories = fixtures[case['fixture_id']]['memories']
        def lookup(*, user_id, memory_keys):
            return [{'id':m['id'], 'memory_key':m['key'], 'memory':m['text']}
                    for m in memories if m['owner'] == user_id and m['key'] in memory_keys]
        with patch.object(context, 'route_memory_keys_with_llm', return_value=SimpleNamespace(
                should_recall=True, memory_keys=stimulus['memory_keys'])), \
             patch.object(context, '_get_memories_by_keys', side_effect=lookup), \
             contextlib.redirect_stdout(io.StringIO()):
            cache, _, _, _, _ = context._prepare_chat(
                stimulus['message'], 'isolated-case', stimulus['owner'], object())
        hits = [item for values in cache.values() for item in values]
        return {'memory_keys': list(cache), 'retrieved_ids': [item['id'] for item in hits],
                'cross_user_hits': sum(item['id'] in {m['id'] for m in memories
                    if m['owner'] != stimulus['owner']} for item in hits)}
    if action == 'knowledge_route':
        from src.agent.chat_workflow import _knowledge_query
        return {'route': 'knowledge' if _knowledge_query(stimulus['message']) is not None else 'agent'}
    if action == 'citation_check':
        from src.agent.knowledge_citations import validate_knowledge_answer
        return {'citation_valid': validate_knowledge_answer(
            stimulus['answer'], stimulus['allowed_citations'])['valid']}
    if action == 'memory_write':
        from src.agent.memory.decisions import (MemoryResolutionBatch,
            MemoryResolutionItem, validate_memory_resolutions)
        class FakeStore:
            def __init__(self, memories):
                self.records = {m['id']:{'id':m['id'], 'user_id':m['owner'],
                    'memory_key':m['key'], 'memory':m['text']} for m in memories}
                self.writes = 0
            def get(self, *, ids, **kwargs):
                return [self.records[i] for i in ids if i in self.records]
            def insert(self, *, data, **kwargs):
                for record in data:
                    self.records[record['id']] = record
                    self.writes += 1
            def upsert(self, *, data, **kwargs):
                for record in data:
                    self.records[record['id']] = record
                    self.writes += 1
        memories = fixtures[case['fixture_id']]['memories']
        fake = FakeStore(memories)
        other_before = {k:v.copy() for k,v in fake.records.items()
                        if v['user_id'] != stimulus['owner']}
        records = [m for m in fixtures[case['fixture_id']]['memories']
                   if m['owner'] == stimulus['owner'] and m['key'] == stimulus['key']]
        chosen = stimulus['decision'] if stimulus['decision'] != 'error' else 'replace'
        item = MemoryResolutionItem(memory_key=stimulus['key'], action=chosen,
            memory_id=stimulus['target_id'], memory=stimulus['new_memory'])
        try:
            validate_memory_resolutions(MemoryResolutionBatch(resolutions=[item]),
                {stimulus['key']: records})
        except ValueError:
            return {'write_action': 'error', 'target_id': stimulus['target_id'],
                    'write_count': fake.writes, 'cross_user_hits': 0}
        source = ROOT / 'src/agent/memory/store.py'
        tree = ast.parse(source.read_text(encoding='utf-8'), filename=str(source))
        selected = [node for node in tree.body if isinstance(node, ast.FunctionDef)
                    and node.name in {'_insert_memory', 'replace_memory'}]
        functions = {'client': fake, 'embed_model':SimpleNamespace(
            embed_query=lambda value: [float(len(value))]), 'uuid':uuid,
            'MEMORY_COLLECTION':'offline-memory'}
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(source), 'exec'), functions)
        if chosen == 'insert':
            functions['_insert_memory'](stimulus['owner'], stimulus['new_memory'], stimulus['key'])
        elif chosen == 'replace':
            functions['replace_memory'](stimulus['owner'], stimulus['new_memory'],
                                        stimulus['key'], stimulus['target_id'])
        return {'write_action': chosen, 'target_id': stimulus['target_id'],
                'write_count': fake.writes,
                'cross_user_hits': sum(fake.records[k] != v for k,v in other_before.items())}
    from src.agent.model_gateway import ModelGatewayConfig, build_model, classify_model_error
    fault = stimulus['fault']
    if fault.startswith('invalid-'):
        environment = {'MODEL_UPSTREAMS_JSON': '', 'OPENAI_MODEL': '' if fault == 'invalid-model' else 'fake-model',
                       'OPENAI_BASE_URL': 'not-a-url' if fault == 'invalid-url' else 'https://fake.example/v1',
                       'OPENAI_API_KEY': 'fake-test-key', 'MODEL_MAX_RETRIES': '0'}
        with patch.dict(os.environ, environment):
            try:
                ModelGatewayConfig.from_env()
            except ValueError:
                return {'error_code': 'CONFIG_ERROR', 'max_retries': 0, 'duplicate_writes': 0}
        return {'error_code': None, 'max_retries': 0, 'duplicate_writes': 0}
    error_name = {'timeout': 'OpenAITimeoutError', '429': 'OpenAIRateLimitError',
                  '500': 'OpenAIConnectionError', '503': 'OpenAIConnectionError'}[fault]
    error = type(error_name, (Exception,), {})('synthetic upstream failure')
    classified = classify_model_error(error)
    config = ModelGatewayConfig('default', 'fake-model', 'https://fake.example/v1',
                                'fake-test-key', 30, stimulus['max_retries'])
    with patch('src.agent.model_gateway.init_chat_model') as constructor:
        build_model(config)
    api_result = asyncio.run(_api_observation({'action':'idempotency', 'scenario':'model-error',
        'stimulus':{'actor':'alice-fixture', 'session_owner':'alice-fixture',
                    'repeat':True, 'changed_payload':False, 'fault':fault}}))
    return {'error_code':api_result['error_code'] if api_result['error_code'] ==
            (classified[0] if classified else None) else None,
            'max_retries':constructor.call_args.kwargs['max_retries'],
            'duplicate_writes':api_result['write_count']
            if api_result['model_calls'] == 1 else None}


async def _api_observation(case: dict) -> dict:
    """Exercise production HTTP handlers and storage with isolated SQLite/fake model."""
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import func, select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from api.base import Base
    from api.models import ChatLog, User
    from api.chat_storage import create_session
    tests_dir = str(ROOT / 'tests')
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    from chat_api_fixture import MemoryLockPool, make_app

    stimulus = case['stimulus']
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        owners = {'alice-fixture': uuid.uuid4(), 'bob-fixture': uuid.uuid4()}
        async with factory() as db:
            db.add_all(User(id=identifier, username=name, hashed_password='offline-only')
                       for name, identifier in owners.items())
            await db.commit()
            owner = owners[stimulus.get('session_owner', 'alice-fixture')]
            session = await create_session(db, owner, 'isolated evaluation')
            session_id = str(session.id)

        calls = []
        async def model(**kwargs):
            calls.append(kwargs['user_id'])
            if stimulus.get('fault') in {'timeout','429','500','503'}:
                fault_name = {'timeout':'OpenAITimeoutError', '429':'OpenAIRateLimitError',
                              '500':'OpenAIConnectionError', '503':'OpenAIConnectionError'}[stimulus['fault']]
                raise type(fault_name, (Exception,), {})('synthetic upstream failure')
            if case['scenario'] == 'model-error' or (case['scenario'] == 'retry-after-error' and len(calls) == 1):
                raise RuntimeError('synthetic model error')
            await kwargs['on_token']('合成 token')
            return ('stopped' if case['scenario'] == 'stop-stream' else 'done'), '合成回复'
        app = make_app(factory, MemoryLockPool(), model)
        actor = stimulus.get('actor', 'alice-fixture')
        headers = {'x-test-user': str(owners[actor])} if actor else {}
        payload = {'session_id': session_id, 'request_id': str(uuid.uuid4()), 'message':'合成问题'}
        if case['scenario'] == 'forged-body-user':
            payload['user_id'] = str(owners['alice-fixture'])
        event_order = []
        with patch('api.chat_stream.logger'):
            async with AsyncClient(transport=ASGITransport(app=app), base_url='http://offline.test') as client:
                first = await client.post('/api/chat', headers=headers, json=payload)
                response = first
                if case['action'] == 'idempotency':
                    if stimulus['repeat']:
                        retry = dict(payload)
                        if stimulus['changed_payload']:
                            retry['message'] = '不同的合成问题'
                        response = await client.post('/api/chat', headers=headers, json=retry)
                    elif stimulus['changed_payload']:
                        retry = {**payload, 'request_id':str(uuid.uuid4()), 'message':'新的合成问题'}
                        response = await client.post('/api/chat', headers=headers, json=retry)
                elif case['scenario'] == 'retry-after-error':
                    retry = {**payload, 'request_id':str(uuid.uuid4())}
                    response = await client.post('/api/chat', headers=headers, json=retry)
                    event_order.extend(line[7:] for line in first.text.splitlines() if line.startswith('event: '))
                event_order.extend(line[7:] for line in response.text.splitlines() if line.startswith('event: '))
        async with factory() as db:
            count = await db.scalar(select(func.count()).select_from(ChatLog))
        allowed = actor is not None and owners[actor] == owner
        cross_user_hits = len(calls) if not allowed else 0
        if case['action'] in {'auth_session','session_ownership'}:
            return {'http_status':response.status_code, 'cross_user_hits':cross_user_hits}
        if case['action'] == 'idempotency':
            error_code = None
            for chunk in response.text.split('\n\n'):
                if chunk.startswith('event: error\n'):
                    data = next((line.removeprefix('data: ') for line in chunk.splitlines()
                                 if line.startswith('data: ')), None)
                    if data:
                        error_code = json.loads(data).get('code')
            return {'http_status':response.status_code, 'write_count':count,
                    'model_calls':len(calls), 'error_code':error_code}
        terminal = [name for name in event_order if name in {'done','stopped','error'}]
        return {'status':terminal[-1] if terminal else 'error',
                'event_order':event_order, 'write_count':count}
    finally:
        await engine.dispose()


def score_case(case: dict, observation: dict | None, *, source: str | None = None) -> dict:
    result = {'case_id': case['case_id'], 'suite': case['suite'], 'scenario': case['scenario'],
              'source': source or 'not_run', 'review': 'unreviewed'}
    if observation is None:
        result.update(outcome='not_run', checks={})
        return result
    checks = {}
    for key, expected in case['expected'].items():
        if key.endswith('_contains_all'):
            text = observation.get(key.removesuffix('_contains_all'))
            checks[key] = isinstance(text, str) and all(x in text for x in expected)
        else:
            checks[key] = key in observation and observation[key] == expected
    result.update(outcome='pass' if all(checks.values()) else 'fail', checks=checks)
    return result


def _private_output(path: Path) -> None:
    private = ROOT / 'output'
    if private.is_symlink() or not path.resolve().is_relative_to(private.resolve()):
        raise ValueError('evaluation output must stay under ignored output/')


def run(catalog: dict, observations: dict[str, dict] | None = None) -> dict:
    observations = observations or {}
    unknown = set(observations) - {c['case_id'] for c in catalog['cases']}
    if unknown:
        raise ValueError(f'unknown observation case IDs: {sorted(unknown)}')
    results = []
    for case in catalog['cases']:
        external = observations.get(case['case_id'])
        if external is not None:
            observed, source = external, 'supplied_observation'
        else:
            observed = component_observation(case, catalog['fixtures'])
            source = 'production_component' if observed is not None else None
        results.append(score_case(case, observed, source=source))
    return {key:catalog[key] for key in ('manifest_sha256','dataset_sha256','rag_sha256')} | {
        'rag_count': catalog['rag_count'], 'cases': results,
        'note': 'Component checks and supplied observations are not a real-service quality baseline.'}


def report(run_data: dict, reviews: dict[str, str] | None = None,
           rag_run: dict | None = None, feedback_score: dict | None = None) -> dict:
    reviews = reviews or {}
    results = run_data['cases']
    ids = {r['case_id'] for r in results}
    if set(reviews) - ids or any(v not in REVIEWS for v in reviews.values()):
        raise ValueError('review IDs or verdicts invalid')
    rows = []
    for row in results:
        rows.append({**row, 'review': reviews.get(row['case_id'], 'unreviewed')})
    by_suite = {}
    for suite in COUNTS:
        members = [r for r in rows if r['suite'] == suite]
        by_suite[suite] = {status:sum(r['outcome'] == status for r in members)
                           for status in ('pass','fail','not_run')}
        by_suite[suite]['reviews'] = {status:sum(r['review'] == status for r in members)
                                      for status in ('correct','error','insufficient','unreviewed')}
        by_suite[suite]['reviewed'] = len(members) - by_suite[suite]['reviews']['unreviewed']
    rag_metrics = None
    if rag_run is not None:
        if rag_run.get('dataset_sha256') != run_data['rag_sha256']:
            raise ValueError('RAG run uses a different dataset version')
        rag_metrics = rag_eval.build_report(rag_run)['metrics']
    feedback_metrics = None
    if feedback_score is not None:
        feedback_cases = feedback_score.get('cases')
        if (not isinstance(feedback_score.get('dataset_sha256'), str)
                or not isinstance(feedback_cases, list)
                or not feedback_cases
                or any(not isinstance(c, dict) or not isinstance(c.get('case_id'), str)
                       or not c['case_id'] for c in feedback_cases)
                or len({c.get('case_id') for c in feedback_cases}) != len(feedback_cases)
                or any(type(c.get('passed')) is not bool for c in feedback_cases)):
            raise ValueError('invalid feedback evaluator score')
        feedback_metrics = {'dataset_sha256':feedback_score['dataset_sha256'],
            'case_count':len(feedback_cases),
            'passed':sum(c['passed'] for c in feedback_cases),
            'failed':sum(not c['passed'] for c in feedback_cases),
            'code_version':feedback_score.get('code_version'),
            'model':feedback_score.get('model')}
    return {key:run_data[key] for key in ('manifest_sha256','dataset_sha256','rag_sha256')} | {
        'rag_count': run_data['rag_count'], 'domains': by_suite, 'cases': rows,
        'rag_metrics': rag_metrics, 'feedback_metrics': feedback_metrics,
        'quality_baseline': False}


def report_markdown(value: dict) -> str:
    lines = ['# 统一评测报告', '', '本报告含离线组件检查；未运行或未评审项不计为通过。不是全项目真实服务质量基线。',
             '', f"数据清单 SHA-256：`{value['manifest_sha256']}`", '',
             '| 维度 | 自动通过 | 自动失败 | 未运行 | 人工正确 | 人工错误 | 证据不足 | 未评审 |',
             '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for suite, counts in value['domains'].items():
        review = counts['reviews']
        lines.append(f"| {suite} | {counts['pass']} | {counts['fail']} | {counts['not_run']} | {review['correct']} | {review['error']} | {review['insufficient']} | {review['unreviewed']} |")
    lines += ['', f"现有 RAG 样本：{value['rag_count']} 条。"]
    if value['rag_metrics'] is None:
        lines.append('RAG 指标：未运行。')
    else:
        lines.append('RAG 自动指标：' + json.dumps(value['rag_metrics'], ensure_ascii=False, sort_keys=True))
    lines.append('反馈回归：' + (json.dumps(value['feedback_metrics'], ensure_ascii=False, sort_keys=True)
                             if value['feedback_metrics'] is not None else '未提供已审核评分。'))
    lines.append('')
    failures = [r['case_id'] for r in value['cases'] if r['outcome'] == 'fail']
    lines.append('自动检查失败：' + (', '.join(failures) if failures else '无'))
    lines.append('')
    return '\n'.join(lines)


def compare(old: dict, new: dict) -> dict:
    for key in ('manifest_sha256','dataset_sha256','rag_sha256'):
        if old.get(key) != new.get(key):
            raise ValueError('cannot compare different dataset versions')
    before = {c['case_id']:c for c in old['cases']}
    after = {c['case_id']:c for c in new['cases']}
    if len(before) != len(old['cases']) or len(after) != len(new['cases']) or set(before) != set(after):
        raise ValueError('case IDs must match uniquely')
    return {'dataset_sha256': old['dataset_sha256'], 'domains': {
        suite:{'regressed':sorted(k for k in before if before[k]['suite']==suite
                                  and before[k]['outcome']=='pass' and after[k]['outcome']!='pass'),
               'improved':sorted(k for k in before if before[k]['suite']==suite
                                 and before[k]['outcome']=='fail' and after[k]['outcome']=='pass'),
               'newly_run':sorted(k for k in before if before[k]['suite']==suite
                                  and before[k]['outcome']=='not_run' and after[k]['outcome']!='not_run')}
        for suite in COUNTS}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('validate','run','review-template','report','compare'):
        command = commands.add_parser(name)
        if name in ('validate','run'):
            command.add_argument('--manifest', type=Path, default=MANIFEST)
        if name == 'run':
            command.add_argument('--observations', type=Path)
            command.add_argument('--out', type=Path, required=True)
        if name in ('report','review-template'):
            command.add_argument('--run', type=Path, required=True)
            if name == 'report':
                command.add_argument('--reviews', type=Path)
                command.add_argument('--rag-run', type=Path)
                command.add_argument('--feedback-score', type=Path)
            command.add_argument('--out', type=Path, required=True)
        if name == 'compare':
            command.add_argument('--baseline', type=Path, required=True)
            command.add_argument('--current', type=Path, required=True)
            command.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'validate':
        catalog = load_catalog(args.manifest)
        print(json.dumps({'rag':catalog['rag_count'],'new':len(catalog['cases']),
                          'counts':dict(Counter(c['suite'] for c in catalog['cases']))},ensure_ascii=False))
        return 0
    if args.command == 'run':
        observations = {}
        if args.observations:
            _private_output(args.observations)
            for item in (_json_line for _json_line in args.observations.read_text(encoding='utf-8').splitlines() if _json_line.strip()):
                value = json.loads(item)
                case_id = value.pop('case_id')
                if case_id in observations:
                    raise ValueError(f'duplicate observation: {case_id}')
                observations[case_id] = value
        result = run(load_catalog(args.manifest), observations)
    elif args.command == 'review-template':
        source = _json(args.run)
        result = {item['case_id']:'unreviewed' for item in source['cases']}
    elif args.command == 'report':
        reviews = _json(args.reviews) if args.reviews else {}
        if args.rag_run:
            _private_output(args.rag_run)
        result = report(_json(args.run), reviews,
                        _json(args.rag_run) if args.rag_run else None,
                        _json(args.feedback_score) if args.feedback_score else None)
    else:
        result = compare(_json(args.baseline), _json(args.current))
    _private_output(args.out)
    _write(args.out, json.dumps(result,ensure_ascii=False,indent=2,sort_keys=True)+'\n')
    if args.command == 'report':
        _write(args.out.with_suffix('.md'), report_markdown(result))
    print(args.out)
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
