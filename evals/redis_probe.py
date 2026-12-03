"""Isolated Redis/PG measurement without any model API requests."""
import argparse
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from execution_runtime import RunControl
from memory_retrieval import HybridRetriever, RedisVectorCache, VectorCache
from memory_store import Memory
from postgres_store import connect
from redis_runtime import RedisBackend
from web_runtime import WebService


def wait_for(predicate):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        value = predicate()
        if value:
            return value
        sleep(0.02)
    raise AssertionError('Isolated measurement did not finish')


def web_measurement(redis_url):
    counts, lock = Counter(), Lock()

    @contextmanager
    def counted_connect(dsn):
        with connect(dsn) as db:
            execute = db.execute
            def counted(sql, params=None):
                with lock:
                    if 'SELECT status FROM codeagent.web_approvals' in sql:
                        counts['approval_reads'] += 1
                    if 'SELECT seq, data FROM codeagent.web_events' in sql and 'seq <=' in sql:
                        counts['snapshot_event_reads'] += 1
                return execute(sql, params)
            db.execute = counted
            yield db

    dsn = os.environ['TRAILCODE_TEST_DATABASE_URL']
    with TemporaryDirectory() as directory, patch.dict(os.environ, {'CODEAGENT_REDIS_URL': redis_url}), patch('web_runtime.connect', counted_connect):
        results = {}
        def execute(run, message, service):
            control = RunControl(timeout=10)
            results[str(run)] = service.confirm(run, control, 'edit_file', {'path': 'fixture.txt'}, service.workspace)
            service.emit(run, {'kind': 'run.finished', 'status': 'completed'})
        owner = WebService(dsn, directory, 'redis-probe', 'actor', executor=execute)
        remote = WebService(dsn, directory, 'redis-probe', 'actor', executor=execute)
        try:
            if redis_url:
                assert owner.wakeup.subscribed.wait(3) and remote.wakeup.subscribed.wait(3)
            session = owner.create_session()
            run = owner.submit(session, uuid4().hex, 'approval fixture')['run_id']
            pending = wait_for(lambda: next((row for row in owner.snapshot(session)['runs'] if row['pending_approvals']), None))
            before = counts['approval_reads']
            sleep(1.05)
            idle_reads = counts['approval_reads'] - before
            remote.approve(run, pending['pending_approvals'][0]['approval_id'], True)
            wait_for(lambda: run in results)
            wait_for(lambda: owner.snapshot(session)['runs'][0]['status'] == 'completed')
            snapshot = owner.snapshot(session)
            if owner.redis:
                owner.redis.delete('event-snapshot', [run, snapshot['runs'][0]['cursor']])
            counts['snapshot_event_reads'] = 0
            for _ in range(3):
                assert owner.snapshot(session) == snapshot
            return {'idle_window_seconds': 1.05, 'approval_reads_during_idle': idle_reads,
                    'three_snapshot_event_reads': counts['snapshot_event_reads'],
                    'approved': results[run], 'snapshot_unchanged': True}
        finally:
            owner.close()
            remote.close()


def vector_measurement(redis_url):
    from redis import Redis
    class Encoder:
        identity = 'isolated-counter-encoder-v1'
        backend = 'local_sentence_transformers'
        cache_enabled = True
        def __init__(self):
            self.calls, self.texts = 0, 0
        def encode(self, texts):
            self.calls += 1
            self.texts += len(texts)
            return [[1., 0.] for _ in texts]
    with TemporaryDirectory() as directory:
        encoder = Encoder()
        cache = VectorCache(Path(directory) / 'cache.sqlite3')
        client = None
        if redis_url:
            client = Redis.from_url(redis_url, socket_timeout=0.25)
            cache = RedisVectorCache(RedisBackend(client, ['vector-probe', uuid4().hex]), cache)
        try:
            engine = HybridRetriever(provider=encoder, cache=cache)
            entries = [Memory('probe-' + str(i), 'project', 'fixture', 'stable text') for i in range(8)]
            for _ in range(5):
                selected, diagnostic = engine.search(entries, 'stable text')
                assert len(selected) == 8
            return {'searches': 5, 'documents': 8, 'encoder_calls': encoder.calls,
                    'encoded_texts': encoder.texts, 'final_query_cache_hit': diagnostic['query_cache_hit']}
        finally:
            if client:
                client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    redis_url = os.environ['TRAILCODE_TEST_REDIS_URL']
    with connect(os.environ['TRAILCODE_TEST_DATABASE_URL']) as db:
        db.initialize()
    result = {'scope': 'One isolated run; same authored fixture and counter encoder; no model API or actual BGE latency benchmark.',
              'web_without_redis': web_measurement(''), 'web_with_redis': web_measurement(redis_url),
              'vectors_sqlite': vector_measurement(''), 'vectors_redis': vector_measurement(redis_url)}
    assert result['web_with_redis']['approval_reads_during_idle'] < result['web_without_redis']['approval_reads_during_idle']
    assert result['web_with_redis']['three_snapshot_event_reads'] == 1
    assert result['vectors_redis']['encoder_calls'] == 2
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
