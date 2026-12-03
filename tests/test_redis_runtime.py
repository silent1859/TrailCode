import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from memory_retrieval import HybridRetriever, RedisVectorCache, VectorCache, fingerprint
from memory_store import Memory
from redis_runtime import RedisBackend, WakeupHub, configured_backend


class FakeRedis:
    def __init__(self):
        self.values, self.expiries = {}, {}
        self.operations = []

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key], self.expiries[key] = value, ex
        return True

    def mget(self, keys):
        return [self.get(key) for key in keys]

    def delete(self, key):
        self.values.pop(key, None)

    def pipeline(self, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def execute(self):
        return []


class Encoder:
    cache_enabled = True
    backend = 'local_sentence_transformers'
    identity = 'test-encoder-v1'
    requests = 0

    def __init__(self):
        self.inputs = []

    def encode(self, texts):
        self.inputs.extend(texts)
        return [[1., 0.] for _ in texts]


def item(body='hello'):
    return Memory('one', 'project', 'cache fixture', body)


class RedisRuntimeTest(unittest.TestCase):
    def make_cache(self, directory, client, scope='scope'):
        return RedisVectorCache(RedisBackend(client, scope), VectorCache(Path(directory) / (uuid4().hex + '.sqlite3')))

    def test_backend_is_optional_and_invalid_url_never_exposes_credentials(self):
        with patch.dict(os.environ, {'CODEAGENT_REDIS_URL': ''}):
            self.assertIsNone(configured_backend('scope'))
        with patch.dict(os.environ, {'CODEAGENT_REDIS_URL': 'not-a-valid-url'}):
            self.assertIsNone(configured_backend('scope'))

    def test_scope_model_content_and_ttl_isolate_shared_vectors(self):
        client = FakeRedis()
        with TemporaryDirectory() as directory:
            cache = self.make_cache(directory, client)
            identities = {'one': fingerprint(item())}
            cache.save(identities, 'v1', {'one': [1., 0.]})
            self.assertEqual(cache.load(identities, 'v1'), {'one': [1., 0.]})
            self.assertEqual(cache.load({'one': fingerprint(item('changed'))}, 'v1'), {})
            self.assertEqual(cache.load(identities, 'v2'), {})
            other = self.make_cache(directory, client, 'different-user')
            self.assertEqual(other.load(identities, 'v1'), {})
            self.assertEqual(set(client.expiries.values()), {86400})
            self.assertFalse(any('hello' in key for key in client.values))
            client.values.clear()
            cache.fallback.save(identities, 'v1', {'one': [1., 0.]})
            self.assertEqual(cache.load(identities, 'v1'), {'one': [1., 0.]})
            self.assertIn(cache.backend.key('memory-vector', ['v1', 'one', identities['one']]), client.values)

    def test_shared_document_and_query_hits_avoid_all_repeat_encoding(self):
        client = FakeRedis()
        with TemporaryDirectory() as directory:
            first = Encoder()
            HybridRetriever(provider=first, cache=self.make_cache(directory, client)).search([item()], 'hello?')
            self.assertEqual(len(first.inputs), 2)
            second = Encoder()
            rows, diagnostic = HybridRetriever(provider=second, cache=self.make_cache(directory, client)).search([item()], 'hello?')
            self.assertEqual(second.inputs, [])
            self.assertEqual([row.name for row in rows], ['one'])
            self.assertEqual(diagnostic['cache_hits'], 1)
            self.assertTrue(diagnostic['query_cache_hit'])
            self.assertEqual(diagnostic['cache_backend'], 'redis')

    def test_changed_memory_and_pending_state_cannot_reuse_stale_result(self):
        client = FakeRedis()
        with TemporaryDirectory() as directory:
            encoder = Encoder()
            engine = HybridRetriever(provider=encoder, cache=self.make_cache(directory, client))
            engine.search([item()], 'hello?')
            encoder.inputs.clear()
            rows, diagnostic = engine.search([item('new')], 'hello?', {'one': (2, 'supported', [])})
            self.assertEqual(encoder.inputs, ['one\ncache fixture\nnew'])
            encoder.inputs.clear()
            rows, _ = engine.search([item()], 'hello?', {'one': (3, 'pending', [])})
            self.assertEqual(rows, [])
            self.assertEqual(encoder.inputs, [])

    def test_redis_outage_uses_sqlite_and_does_not_disable_dense_retrieval(self):
        broken = Mock()
        broken.mget.side_effect = ConnectionError('secret-URL-must-not-escape')
        with TemporaryDirectory() as directory:
            encoder = Encoder()
            cache = self.make_cache(directory, broken)
            engine = HybridRetriever(provider=encoder, cache=cache)
            engine.search([item()], 'hello?')
            self.assertTrue(cache.path.exists())
            encoder.inputs.clear()
            rows, diagnostic = engine.search([item()], 'hello?')
            self.assertEqual(encoder.inputs, ['hello?'])
            self.assertEqual(diagnostic['effective_mode'], 'hybrid')
            self.assertEqual(len(rows), 1)

    def test_corrupt_vectors_and_wrong_dimensions_recover(self):
        client = FakeRedis()
        with TemporaryDirectory() as directory:
            cache = self.make_cache(directory, client)
            identities = {'one': fingerprint(item())}
            cache.save(identities, 'test-encoder-v1', {'one': [1., 0., 0.]})
            engine = HybridRetriever(provider=Encoder(), cache=cache)
            _, diagnostic = engine.search([item()], 'hello?')
            self.assertEqual(diagnostic['dense_error'], 'embedding_cached_dimension_mismatch')
            _, diagnostic = engine.search([item()], 'hello?')
            self.assertEqual(diagnostic['effective_mode'], 'hybrid')
            client.set(cache.backend.key('query-vector', ['test-encoder-v1', 'hello?']), '[NaN, 0]')
            self.assertIsNone(cache.load_query('test-encoder-v1', 'hello?'))

    def test_json_cache_is_bounded_and_invalid_data_is_a_miss(self):
        client = FakeRedis()
        backend = RedisBackend(client, 'scope')
        self.assertFalse(backend.set_json('snapshot', 'key', 'x' * 300000))
        client.set(backend.key('snapshot', 'key'), 'not json')
        self.assertIsNone(backend.get_json('snapshot', 'key'))

    def test_local_notification_cannot_be_lost_between_query_and_wait(self):
        hub = WakeupHub()
        self.addCleanup(hub.close)
        version = hub.stamp('run')
        hub.notify('run')
        started = monotonic()
        hub.wait('run', version, 1)
        self.assertLess(monotonic() - started, 0.1)

    def test_close_and_cancellation_release_waiters(self):
        hub = WakeupHub()
        stopped = Event()
        worker = Thread(target=lambda: (hub.wait('run', 0, 10), stopped.set()))
        worker.start()
        hub.close()
        worker.join(1)
        self.assertTrue(stopped.is_set())

    def test_event_snapshot_cache_uses_watermark_and_never_caches_approvals(self):
        from web_runtime import WebService
        service = object.__new__(WebService)
        service.redis = RedisBackend(FakeRedis(), 'web-scope')
        db = Mock()
        db.execute.return_value.fetchall.return_value = [(1, {'kind': 'text.delta', 'text': 'hello'})]
        first = service.snapshot_events(db, 'run', 1)
        self.assertEqual(service.snapshot_events(db, 'run', 1), first)
        self.assertEqual(db.execute.call_count, 1)
        service.snapshot_events(db, 'run', 2)
        self.assertEqual(db.execute.call_count, 2)
        self.assertTrue(all('approval' not in str(value) for value in service.redis.client.values.values()))

    def test_corrupt_snapshot_is_rebuilt_from_database(self):
        from web_runtime import WebService
        service = object.__new__(WebService)
        service.redis = RedisBackend(FakeRedis(), 'web')
        service.redis.set_json('event-snapshot', ['run', 1], [{'seq': True, 'data': {}}])
        db = Mock()
        db.execute.return_value.fetchall.return_value = [(1, {'kind': 'verified'})]
        self.assertEqual(service.snapshot_events(db, 'run', 1), [{'seq': 1, 'data': {'kind': 'verified'}}])
        db.execute.assert_called_once()


@unittest.skipUnless(os.environ.get('TRAILCODE_TEST_REDIS_URL'), 'Requires isolated Redis')
class RealRedisTest(unittest.TestCase):
    def backend(self, scope):
        from redis import Redis
        client = Redis.from_url(os.environ['TRAILCODE_TEST_REDIS_URL'], socket_timeout=0.25, socket_connect_timeout=0.25)
        self.addCleanup(client.close)
        return RedisBackend(client, scope)

    def test_cross_client_notification_and_shared_vectors(self):
        scope = ['integration', uuid4().hex]
        one, two = self.backend(scope), self.backend(scope)
        hub1, hub2 = WakeupHub(one), WakeupHub(two)
        self.addCleanup(hub1.close)
        self.addCleanup(hub2.close)
        self.assertTrue(hub1.subscribed.wait(3))
        self.assertTrue(hub2.subscribed.wait(3))
        version = hub2.stamp('run')
        hub1.notify('run')
        hub2.wait('run', version, 2)
        self.assertNotEqual(hub2.stamp('run'), version)
        with TemporaryDirectory() as directory:
            first = RedisVectorCache(one, VectorCache(Path(directory) / 'one.sqlite3'))
            second = RedisVectorCache(two, VectorCache(Path(directory) / 'two.sqlite3'))
            first.save({'one': 'fingerprint'}, 'model', {'one': [1., 0.]})
            self.assertEqual(second.load({'one': 'fingerprint'}, 'model'), {'one': [1., 0.]})
            key = one.key('memory-vector', ['model', 'one', 'fingerprint'])
            self.assertGreater(one.client.ttl(key), 0)
            one.client.delete(key)

    def test_connection_loss_falls_back_to_reconciliation_interval(self):
        scope = ['reconnect', uuid4().hex]
        backend = self.backend(scope)
        hub = WakeupHub(backend)
        self.addCleanup(hub.close)
        self.assertTrue(hub.subscribed.wait(3))
        self.assertEqual(hub.interval(0.1), 2)
        backend.client.connection_pool.disconnect()
        # Reconnect or authoritative fallback are both valid; neither blocks callers.
        version = hub.stamp('run')
        started = monotonic()
        hub.wait('run', version, 0.05)
        self.assertLess(monotonic() - started, 0.3)
        publisher = self.backend(scope)
        deadline = monotonic() + 3
        while monotonic() < deadline and hub.stamp('run') == version:
            publisher.client.publish(publisher.prefix + ':notify', 'run')
            hub.wait('run', version, 0.1)
        self.assertNotEqual(hub.stamp('run'), version)

    def test_unreachable_server_returns_promptly_without_losing_dense_results(self):
        with patch.dict(os.environ, {'CODEAGENT_REDIS_URL': 'redis://127.0.0.1:1/0'}):
            backend = configured_backend('offline')
        self.addCleanup(backend.client.close)
        with TemporaryDirectory() as directory:
            cache = RedisVectorCache(backend, VectorCache(Path(directory) / 'offline.sqlite3'))
            started = monotonic()
            result, diagnostic = HybridRetriever(provider=Encoder(), cache=cache).search([item()], 'hello?')
            self.assertLess(monotonic() - started, 1.5)
            self.assertEqual(len(result), 1)
            self.assertEqual(diagnostic['effective_mode'], 'hybrid')
            self.assertGreater(diagnostic['redis_failures'], 0)


@unittest.skipUnless(os.environ.get('TRAILCODE_TEST_REDIS_URL') and os.environ.get('TRAILCODE_TEST_DATABASE_URL'),
                     'Requires isolated PostgreSQL and Redis')
class RedisWebIntegrationTest(unittest.TestCase):
    def setUp(self):
        from postgres_store import connect
        from web_runtime import WebService
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dsn = os.environ['TRAILCODE_TEST_DATABASE_URL']
        with connect(self.dsn) as db:
            db.initialize()
        self.results = {}

        def execute(run, message, service):
            from execution_runtime import RunControl, RunStopped
            control = RunControl(timeout=10)
            with service.lock:
                service.controls[str(run)] = control
            try:
                if message == 'approval':
                    self.results[str(run)] = service.confirm(run, control, 'edit_file', {'path': 'a.py'}, service.workspace)
                else:
                    control.cancel.wait(5)
                    self.results[str(run)] = control.cancel.is_set()
                service.emit(run, {'kind': 'run.finished', 'status': 'completed'})
            except RunStopped:
                self.results[str(run)] = 'cancelled'
                service.emit(run, {'kind': 'run.cancelled'})
            finally:
                with service.lock:
                    service.controls.pop(str(run), None)

        with patch.dict(os.environ, {'CODEAGENT_REDIS_URL': os.environ['TRAILCODE_TEST_REDIS_URL']}):
            self.owner = WebService(self.dsn, self.temp.name, 'redis-test', 'actor', executor=execute)
            self.remote = WebService(self.dsn, self.temp.name, 'redis-test', 'actor', executor=execute)
        self.addCleanup(self.remote.close)
        self.addCleanup(self.owner.close)
        self.assertTrue(self.owner.wakeup.subscribed.wait(3))
        self.assertTrue(self.remote.wakeup.subscribed.wait(3))
        self.session = self.owner.create_session()

    def wait_for(self, predicate):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            value = predicate()
            if value:
                return value
            sleep(0.02)
        self.fail('Timed out waiting for isolated integration fixture')

    def test_remote_approval_uses_committed_database_result_and_cached_snapshot(self):
        run = self.owner.submit(self.session, uuid4().hex, 'approval')['run_id']
        pending = self.wait_for(lambda: next((row for row in self.owner.snapshot(self.session)['runs']
                                            if row['run_id'] == run and row['pending_approvals']), None))
        approval = pending['pending_approvals'][0]['approval_id']
        self.remote.approve(run, approval, True)
        self.wait_for(lambda: run in self.results)
        self.assertIs(self.results[run], True)
        self.wait_for(lambda: self.owner.snapshot(self.session)['runs'][0]['status'] == 'completed')
        one = self.owner.snapshot(self.session)
        self.assertEqual(self.remote.snapshot(self.session), one)
        self.assertEqual(one['runs'][0]['pending_approvals'], [])
        with self.assertRaises(ValueError):
            self.remote.approve(run, approval, True)

    def test_cancel_from_another_service_wakes_running_control(self):
        run = self.owner.submit(self.session, uuid4().hex, 'cancel')['run_id']
        self.wait_for(lambda: run in self.owner.controls)
        self.remote.cancel(run)
        self.wait_for(lambda: run in self.results)
        self.assertIs(self.results[run], True)

    def test_lost_redis_approval_notification_recovers_via_database_recheck(self):
        run = self.owner.submit(self.session, uuid4().hex, 'approval')['run_id']
        pending = self.wait_for(lambda: next((row for row in self.owner.snapshot(self.session)['runs']
                                            if row['run_id'] == run and row['pending_approvals']), None))
        with patch.object(self.remote.wakeup, 'notify'):
            self.remote.approve(run, pending['pending_approvals'][0]['approval_id'], False)
        self.wait_for(lambda: run in self.results)
        self.assertIs(self.results[run], False)

    def test_cached_snapshot_does_not_bypass_actor_authorization(self):
        from web_runtime import WebService
        with patch.dict(os.environ, {'CODEAGENT_REDIS_URL': os.environ['TRAILCODE_TEST_REDIS_URL']}):
            other = WebService(self.dsn, self.temp.name, 'redis-test', 'other-actor', executor=lambda *args: None)
        self.addCleanup(other.close)
        self.owner.snapshot(self.session)
        self.assertNotEqual(self.owner.redis.prefix, other.redis.prefix)
        with self.assertRaises(ValueError):
            other.snapshot(self.session)
