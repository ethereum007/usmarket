"""Malformed remote storage JSON must not confirm data or escape fixed feedback."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from app.services import swing_repository, us_remote_plans, us_remote_research, us_remote_jobs


@pytest.mark.parametrize('module', [us_remote_plans, us_remote_research, us_remote_jobs])
def test_slow_small_chunks_expire_close_and_allow_later_read(module, monkeypatch):
    from app.services import us_remote_transport as transport
    clock = [0.0]
    monkeypatch.setattr(transport, 'monotonic', lambda: clock[0], raising=False)
    streams = []
    class SlowBody(httpx.SyncByteStream):
        def __init__(self):self.reads, self.closed = 0, False
        def __iter__(self):
            for chunk in [b'['] + [b' '] * 98 + [b']']:
                self.reads += 1
                clock[0] += 11
                yield chunk
        def close(self):self.closed = True
    def handler(request):
        if streams:
            return httpx.Response(200, content=b'[]')
        stream = SlowBody()
        streams.append(stream)
        return httpx.Response(200, stream=stream)
    def invoke():
        if module is us_remote_plans:
            return module.execute(swing_repository.list_plans, ('private-owner',), 'synthetic-token')
        return module.execute('list', 'synthetic-token')
    original = httpx.Client
    config = SimpleNamespace(SUPABASE_URL='https://apidhmrlawbjvisnadht.supabase.co',
                             SUPABASE_ANON_KEY='synthetic-public-key')
    with patch.object(module, 'settings', config), \
         patch.object(module.httpx, 'Client', lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs)):
        with pytest.raises(HTTPException) as failure:
            invoke()
        assert failure.value.status_code == 503
        assert 'temporarily unavailable' in failure.value.detail or 'storage is unavailable' in failure.value.detail
        assert streams[0].closed
        assert streams[0].reads == 3
        assert invoke() == []


@pytest.mark.parametrize('phase', ['headers', 'end-of-body'])
def test_remote_elapsed_budget_checked_before_body_and_after_eof(phase, monkeypatch):
    from app.services import us_remote_transport as transport
    clock = [0.0]
    monkeypatch.setattr(transport, 'monotonic', lambda: clock[0], raising=False)
    class Body(httpx.SyncByteStream):
        closed, reads = False, 0
        def __iter__(self):
            self.reads += 1
            yield b'[]'
            clock[0] = 30.0
        def close(self):self.closed = True
    stream = Body()
    def handler(request):
        if phase == 'headers':clock[0] = 30.0
        return httpx.Response(200, stream=stream)
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(ValueError, match='time budget'):
            transport.post(client, 'https://example.test/rpc', headers={}, json={})
    assert stream.closed
    assert stream.reads == (0 if phase == 'headers' else 1)


def test_storage_parser_preserves_independent_objects_and_unknown_values():
    from app.services.us_remote_transport import parse_reply
    payload = [{'metadata': {'marker': None}, 'revision': 1},
               {'metadata': {'marker': False}, 'revision': 2}]
    assert parse_reply(httpx.Response(200, json=payload)) == payload


@pytest.mark.parametrize('operation', ['plans-list', 'plans-save', 'plans-conflict', 'research-list', 'jobs-list'])
@pytest.mark.parametrize('ambiguity', ['different', 'identical', 'escaped', 'nested'])
def test_duplicate_storage_fields_reject_without_confirmation_and_recover(operation, ambiguity):
    key = '11111111-1111-4111-8111-111111111111'
    source = {'market': 'US', 'currency': 'USD', 'metadata': {'marker': 2}}
    if operation.startswith('plans-'):
        module = us_remote_plans
        row = {**source, 'id': key, 'revision': 1, 'updated_at': '2026-10-29T09:00:00Z'}
        field, earlier = 'currency', 'INR'
        detail = 'US remote plan storage is unavailable; no save was confirmed'
        def invoke():
            if operation == 'plans-save':
                return module.execute(swing_repository.save_plan, ('private-owner', key, 0, source), 'synthetic-token')
            return module.execute(swing_repository.list_plans, ('private-owner',), 'synthetic-token')
        def recover():
            return module.execute(swing_repository.list_plans, ('private-owner',), 'synthetic-token')
        if operation == 'plans-conflict':
            row, field, earlier = {'code': '40001', 'metadata': {'marker': 2}}, 'code', 'unrecognized'
    else:
        module = us_remote_research if operation == 'research-list' else us_remote_jobs
        row = {'id': key, 'state': 'running', 'updated_at': '2026-10-29T09:00:00Z', 'metadata': {'marker': 2}}
        field, earlier = 'state', 'completed'
        detail = ('US remote research storage is unavailable; publication was not confirmed'
                  if module is us_remote_research else 'Refresh status storage is temporarily unavailable')
        def invoke():return module.execute('list', 'synthetic-token')
        recover = invoke
    encoded = json.dumps(row)
    if ambiguity == 'nested':
        encoded = encoded.replace('"marker": 2', '"marker": 1, "marker": 2')
    else:
        name = json.dumps(field)
        if ambiguity == 'escaped':
            name = '"\\u%04x%s"' % (ord(field[0]), field[1:])
        value = row[field] if ambiguity == 'identical' else earlier
        encoded = '{' + name + ':' + json.dumps(value) + ',' + encoded[1:]
    if operation in {'plans-list', 'research-list', 'jobs-list'}:
        encoded = '[' + encoded + ']'
    replies = []
    def handler(request):
        response = httpx.Response(400 if operation == 'plans-conflict' and not replies else 200,
                                 content=encoded.encode() if not replies else b'[]')
        replies.append(response)
        return response
    original = httpx.Client
    config = SimpleNamespace(SUPABASE_URL='https://apidhmrlawbjvisnadht.supabase.co',
                             SUPABASE_ANON_KEY='synthetic-public-key')
    with patch.object(module, 'settings', config), \
         patch.object(module.httpx, 'Client', lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs)):
        with pytest.raises(HTTPException) as failure:
            invoke()
        assert failure.value.status_code == 503
        assert failure.value.detail == detail
        assert replies[0].is_closed
        assert recover() == []
    assert len(replies) == 2


@pytest.mark.parametrize('operation', ['plans-list', 'plans-save', 'plans-conflict', 'research-list', 'jobs-list'])
def test_nested_storage_reply_fails_closed_and_later_read_succeeds(operation):
    depth = sys.getrecursionlimit() + 100
    payload = b'{"private-synthetic-field":' + b'[' * depth + b'null' + b']' * depth + b'}'
    with pytest.raises(RecursionError):
        json.loads(payload)
    key = '11111111-1111-4111-8111-111111111111'
    if operation.startswith('plans-'):
        module = us_remote_plans
        detail = 'US remote plan storage is unavailable; no save was confirmed'
        def invoke():
            if operation == 'plans-save':
                return module.execute(swing_repository.save_plan,
                                      ('private-owner', key, 0, {'market': 'US', 'currency': 'USD'}), 'synthetic-token')
            return module.execute(swing_repository.list_plans, ('private-owner',), 'synthetic-token')
        def recover():
            return module.execute(swing_repository.list_plans, ('private-owner',), 'synthetic-token')
    else:
        module = us_remote_research if operation == 'research-list' else us_remote_jobs
        detail = ('US remote research storage is unavailable; publication was not confirmed'
                  if module is us_remote_research else 'Refresh status storage is temporarily unavailable')
        def invoke():return module.execute('list', 'synthetic-token')
        recover = invoke
    responses = []
    def handler(request):
        response = httpx.Response(400 if operation == 'plans-conflict' and not responses else 200,
                                 content=payload if not responses else b'[]')
        responses.append(response)
        return response
    client = httpx.Client
    config = SimpleNamespace(SUPABASE_URL='https://apidhmrlawbjvisnadht.supabase.co',
                             SUPABASE_ANON_KEY='synthetic-public-key')
    with patch.object(module, 'settings', config), \
         patch.object(module.httpx, 'Client', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)):
        with pytest.raises(HTTPException) as failure:
            invoke()
        assert failure.value.status_code == 503
        assert failure.value.detail == detail
        assert responses[0].is_closed
        assert recover() == []
    assert len(responses) == 2


@pytest.mark.parametrize('module', [us_remote_plans, us_remote_research, us_remote_jobs])
@pytest.mark.parametrize('compressed', [False, True])
def test_oversized_storage_reply_is_closed_without_confirmation_and_recovers(module, compressed):
    import gzip
    payload = b'[' + b' ' * (17 * 1024 * 1024) + b']'
    encoded = gzip.compress(payload) if compressed else payload
    streams = []
    class Body(httpx.SyncByteStream):
        def __init__(self, data):
            self.data, self.reads, self.closed = data, 0, False
        def __iter__(self):
            for start in range(0, len(self.data), 65536):
                self.reads += 1
                yield self.data[start:start + 65536]
        def close(self):self.closed = True
    def handler(request):
        stream = Body(encoded if not streams else b'[]')
        streams.append(stream)
        return httpx.Response(200, stream=stream,
                              headers={'Content-Encoding': 'gzip'} if compressed and len(streams) == 1 else {})
    client = httpx.Client
    config = SimpleNamespace(SUPABASE_URL='https://apidhmrlawbjvisnadht.supabase.co',
                             SUPABASE_ANON_KEY='synthetic-public-key')
    def invoke():
        if module is us_remote_plans:
            return module.execute(swing_repository.list_plans, ('private-owner',), 'synthetic-token')
        return module.execute('list', 'synthetic-token')
    with patch.object(module, 'settings', config), \
         patch.object(module.httpx, 'Client', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)):
        with pytest.raises(HTTPException) as failure:
            invoke()
        assert failure.value.status_code == 503
        assert streams[0].closed
        if not compressed:
            assert streams[0].reads < len(encoded) // 65536
        assert invoke() == []
        assert streams[1].closed


@pytest.mark.parametrize('status', [200, 400])
@pytest.mark.parametrize('extra', [0, 1])
@pytest.mark.parametrize('compressed', [False, True])
def test_remote_reply_exact_decoded_limit(status, extra, compressed):
    import gzip
    from app.services import us_remote_transport as transport
    payload = b'[' + b' ' * (62 + extra) + b']'
    replies = []
    def handler(request):
        response = httpx.Response(status, content=gzip.compress(payload) if compressed else payload,
                                  headers={'Content-Encoding': 'gzip'} if compressed else {})
        replies.append(response)
        return response
    with patch.object(transport, 'MAX_REPLY_BYTES', 64), \
         httpx.Client(transport=httpx.MockTransport(handler)) as client:
        if extra:
            with pytest.raises(ValueError, match='exceeds size limit'):
                transport.post(client, 'https://example.test/rpc', headers={}, json={})
        else:
            response = transport.post(client, 'https://example.test/rpc', headers={}, json={})
            assert response.status_code == status
            assert response.json() == []
            assert response.content == payload
    assert replies[0].is_closed


@pytest.mark.parametrize('status', [401, 403, 409, 500])
def test_remote_non_json_error_status_does_not_consume_body(status):
    from app.services import us_remote_transport as transport
    class Unreadable(httpx.SyncByteStream):
        closed = False
        def __iter__(self):raise AssertionError('Error body must not be read')
        def close(self):self.closed = True
    stream = Unreadable()
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(status, stream=stream))) as client:
        response = transport.post(client, 'https://example.test/rpc', headers={}, json={})
    assert response.status_code == status
    assert response.content == b''
    assert stream.closed
