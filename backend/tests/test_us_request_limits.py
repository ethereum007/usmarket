import asyncio
import pytest
from fastapi.testclient import TestClient

from app.services import us_request_limits as limits
from app.us_main import app


@pytest.mark.parametrize('phase', ['upload', 'downstream'])
def test_concurrent_private_writes_are_bounded_without_blocking_reads(phase):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        active, reached, sent = [], [], []
        async def receive_holder():
            if phase == 'upload':
                active.append(True)
                if len(active) == 8:entered.set()
                await release.wait()
            return {'type':'http.request','body':b'synthetic','more_body':False}
        async def receive_excess():raise AssertionError('Excess body must not be read')
        async def receive_valid():return {'type':'http.request','body':b'valid','more_body':False}
        async def send(message):sent.append(message)
        async def downstream(scope, receive, send):
            if scope.get('holder'):
                await receive()
                if phase == 'downstream':
                    active.append(True)
                    if len(active) == 8:entered.set()
                await release.wait()
            reached.append(scope['path'])
        middleware = limits.USRequestBodyLimit(downstream)
        scope = {'type':'http','method':'POST','path':'/api/us/plans','headers':[]}
        holders = [asyncio.create_task(middleware({**scope,'holder':True},receive_holder,send)) for _ in range(8)]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await middleware(scope, receive_excess, send)
            assert sent[0]['status'] == 503
            assert sent[-1]['body'] == b'{"detail":"US service is temporarily unavailable"}'
            assert dict(sent[0]['headers'])[b'cache-control'] == b'private, no-store'
            assert dict(sent[0]['headers'])[b'vary'] == b'Authorization'
            assert reached == []
            await middleware({**scope,'method':'GET','path':'/api/health'},receive_excess,send)
            await middleware({**scope,'method':'GET','path':'/api/us/research/packages'},receive_excess,send)
            assert reached == ['/api/health','/api/us/research/packages']
            holders[0].cancel()
            with pytest.raises(asyncio.CancelledError):await holders[0]
            await middleware(scope,receive_valid,send)
            assert reached[-1] == '/api/us/plans'
        finally:
            release.set()
            await asyncio.gather(*holders,return_exceptions=True)
        assert len([path for path in reached if path == '/api/us/plans']) == 8
    asyncio.run(exercise())


@pytest.mark.parametrize('failure', ['disconnect', 'oversized', 'timeout', 'application-error'])
def test_private_write_failures_do_not_leak_admission_capacity(monkeypatch, failure):
    monkeypatch.setattr(limits, 'BODY_DEADLINE_SECONDS', 0.01)
    async def exercise():
        mode, reached = [failure], []
        async def receive():
            if mode[0] == 'timeout':await asyncio.Event().wait()
            if mode[0] == 'disconnect':return {'type':'http.disconnect'}
            return {'type':'http.request','body':b'valid','more_body':False}
        async def downstream(scope, receive, send):
            if mode[0] == 'application-error':raise RuntimeError('Synthetic application failure')
            reached.append(await receive())
        middleware = limits.USRequestBodyLimit(downstream)
        scope = {'type':'http','method':'POST','path':'/api/us/plans','headers':[]}
        if failure == 'oversized':scope['headers'] = [(b'content-length', b'99999999')]
        for _ in range(9):
            sent = []
            async def send(message):sent.append(message)
            if failure == 'application-error':
                with pytest.raises(RuntimeError):await middleware(scope,receive,send)
            else:
                await middleware(scope,receive,send)
                if failure == 'disconnect':assert sent == []
                else:assert sent[0]['status'] == (408 if failure == 'timeout' else 413)
        mode[0] = 'valid'
        scope['headers'] = []
        await middleware(scope,receive,send)
        assert reached == [{'type':'http.request','body':b'valid','more_body':False}]
    asyncio.run(exercise())


async def invoke(messages, headers=(), stalled=False):
    sent, reached, reads = [], [], []
    async def receive():
        reads.append(True)
        if stalled:
            await asyncio.Event().wait()
        return messages.pop(0)
    async def send(message):
        sent.append(message)
    async def downstream(scope, receive, send):
        reached.append(await receive())
    await limits.USRequestBodyLimit(downstream)(
        {'type':'http', 'method':'POST', 'path':'/api/us/plans', 'headers':headers}, receive, send)
    return sent, reached, reads


def test_declared_oversize_rejected_without_read_or_downstream():
    sent, reached, reads = asyncio.run(invoke([], [(b'content-length', b'99999999999999999999')]))
    assert sent[0]['status'] == 413 and reached == [] and reads == []
    assert b'private, no-store' in dict(sent[0]['headers']).values()


def test_stream_limit_stops_before_reading_remaining_body(monkeypatch):
    monkeypatch.setattr(limits, 'MAX_BODY_BYTES', 5)
    messages = [{'type':'http.request','body':b'123','more_body':True},
                {'type':'http.request','body':b'456','more_body':True},
                {'type':'http.request','body':b'PRIVATE_BODY','more_body':False}]
    sent, reached, reads = asyncio.run(invoke(messages, [(b'content-length', b'1')]))
    assert sent[0]['status'] == 413 and reached == [] and len(reads) == 2
    assert len(messages) == 1 and b'PRIVATE_BODY' not in sent[-1]['body']


def test_exact_limit_replays_original_bytes_once(monkeypatch):
    monkeypatch.setattr(limits, 'MAX_BODY_BYTES', 5)
    sent, reached, _ = asyncio.run(invoke([{'type':'http.request','body':b'12','more_body':True},
                                          {'type':'http.request','body':b'345','more_body':False}]))
    assert sent == [] and reached == [{'type':'http.request','body':b'12345','more_body':False}]


def test_receive_deadline_does_not_reach_application(monkeypatch):
    monkeypatch.setattr(limits, 'BODY_DEADLINE_SECONDS', 0.01)
    sent, reached, _ = asyncio.run(invoke([], stalled=True))
    assert sent[0]['status'] == 408 and reached == []


@pytest.mark.parametrize('kind', ['body', 'empty', 'unexpected'])
def test_buffered_receive_cannot_bypass_total_body_deadline(monkeypatch, kind):
    # Awaiting an immediately ready receive coroutine need not yield to the
    # event loop, so its scheduled timeout callback alone is insufficient.
    now = [0.0]
    monkeypatch.setattr(limits, 'monotonic', lambda: now[0], raising=False)
    monkeypatch.setattr(limits, 'BODY_DEADLINE_SECONDS', 1)
    sent, reached, reads = [], [], []
    async def receive():
        reads.append(True)
        now[0] += 0.6
        return {'type':'other' if kind == 'unexpected' else 'http.request',
                'body':b'' if kind == 'empty' else b'x', 'more_body':len(reads) < 2}
    async def send(message):sent.append(message)
    async def downstream(scope, receive, send):reached.append(await receive())
    asyncio.run(limits.USRequestBodyLimit(downstream)(
        {'type':'http','method':'POST','path':'/api/us/plans','headers':[]}, receive, send))
    assert len(reads) == 2 and reached == []
    assert sent[0]['status'] == 408
    assert dict(sent[0]['headers'])[b'cache-control'] == b'private, no-store'
    assert sent[-1]['body'] == b'{"detail":"US request body was not received in time"}'
    _, recovered, _ = asyncio.run(invoke([{'type':'http.request','body':b'valid','more_body':False}]))
    assert recovered == [{'type':'http.request','body':b'valid','more_body':False}]


def test_disconnected_upload_does_not_reach_application():
    sent, reached, _ = asyncio.run(invoke([{'type':'http.disconnect'}]))
    assert sent == [] and reached == []


def test_hosted_entrypoint_limits_body_and_preserves_auth():
    client = TestClient(app)
    assert client.post('/api/us/plans/sizing-preview', content=b'x' * (limits.MAX_BODY_BYTES + 1)).status_code == 413
    assert client.post('/api/us/plans/sizing-preview', json={'trigger':100,'stop':95,'capital':10000,'risk_pct':1,'allocation_cap_pct':20,'direction':'BULL'}).status_code == 401
    assert client.get('/api/health').status_code == 200
