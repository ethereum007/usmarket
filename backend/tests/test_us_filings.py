import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app.services.us_filings import issuer_for, filing_evidence, FilingUnavailable, SecGateway

NOW = datetime(2026, 10, 20, tzinfo=timezone.utc)


@pytest.mark.parametrize('ambiguity', ['ticker', 'escaped-ticker', 'identical-cik', 'issuer', 'items', 'nested-json'])
def test_ambiguous_sec_json_is_not_cached_or_verified_and_later_recovers(ambiguity):
    import sys
    mapping_url = 'https://www.sec.gov/files/company_tickers.json'
    submission_url = 'https://data.sec.gov/submissions/CIK0000000123.json'
    mapping = {'0': {'ticker': 'AAPL', 'cik_str': 123}}
    target = mapping_url if ambiguity in {'ticker', 'escaped-ticker', 'identical-cik'} else submission_url
    if ambiguity == 'ticker':
        malformed = b'{"0":{"ticker":"OTHER","ticker":"AAPL","cik_str":123}}'
    elif ambiguity == 'escaped-ticker':
        malformed = b'{"0":{"ti\\u0063ker":"OTHER","ticker":"AAPL","cik_str":123}}'
    elif ambiguity == 'identical-cik':
        malformed = b'{"0":{"ticker":"AAPL","cik_str":123,"cik_str":123}}'
    elif ambiguity == 'issuer':
        malformed = ('{"cik":"999",' + json.dumps(payload())[1:]).encode()
    elif ambiguity == 'items':
        malformed = json.dumps(payload()).replace('"items":', '"items":["9.01","9.01"],"items":').encode()
    else:
        depth = sys.getrecursionlimit() + 100
        malformed = b'{"metadata":' + b'[' * depth + b'null' + b']' * depth + b'}'
    replies, failed = [], [False]
    def handler(request):
        url = str(request.url)
        if url == target and not failed[0]:
            failed[0] = True
            response = httpx.Response(200, content=malformed)
        else:
            response = httpx.Response(200, json=mapping if url == mapping_url else payload())
        replies.append(response)
        return response
    async def exercise():
        gateway = SecGateway(interval=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(FilingUnavailable, match='^SEC evidence is temporarily unavailable$'):
                await gateway.load('AAPL', client)
            assert target not in gateway.cache
            assert not gateway.lock.locked()
            assert all(response.is_closed for response in replies)
            recovered = await gateway.load('AAPL', client)
            assert recovered['state'] == 'available' and recovered['cik'] == '123'
            assert recovered['earnings_status'] == 'unknown'
            assert len(recovered['filings']) == 2
            assert all(row['earnings_date'] is None for row in recovered['filings'])
    asyncio.run(exercise())


def test_oversized_stream_stops_early_closes_and_can_recover(monkeypatch):
    monkeypatch.setattr('app.services.us_filings.MAX_RESPONSE_BYTES', 100_000)
    class Oversized(httpx.AsyncByteStream):
        def __init__(self): self.chunks = 0; self.closed = False
        async def __aiter__(self):
            for _ in range(100):
                self.chunks += 1
                yield b'x' * 65536
        async def aclose(self): self.closed = True
    stream = Oversized()
    calls = []
    def handler(request):
        calls.append(request.url)
        return httpx.Response(200, stream=stream) if len(calls) == 1 else httpx.Response(200, json={'recovered': True})
    async def exercise():
        gateway = SecGateway(interval=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(FilingUnavailable, match='temporarily unavailable'):
                await gateway.get(client, 'https://www.sec.gov/files/company_tickers.json', 3600)
            assert stream.closed and stream.chunks == 2
            assert not gateway.lock.locked() and gateway.cache == {}
            recovered, _ = await gateway.get(client, 'https://www.sec.gov/files/company_tickers.json', 3600)
            assert recovered == {'recovered': True}
    asyncio.run(exercise())


def test_exact_stream_limit_accepts_original_json(monkeypatch):
    encoded = json.dumps({'value': 'synthetic'}).encode()
    monkeypatch.setattr('app.services.us_filings.MAX_RESPONSE_BYTES', len(encoded))
    async def exercise():
        gateway = SecGateway(interval=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=encoded))) as client:
            value, _ = await gateway.get(client, 'https://www.sec.gov/files/company_tickers.json', 3600)
            assert value == {'value': 'synthetic'}
    asyncio.run(exercise())


def payload():
    return {"cik": "0000000123", "filings": {"recent": {
        "accessionNumber": ["0000000123-26-000001", "0000000123-26-000002"],
        "form": ["8-K", "8-K/A"], "filingDate": ["2026-10-18", "2026-10-19"],
        "acceptanceDateTime": ["2026-10-18T20:00:00Z", "2026-10-19T20:00:00Z"],
        "primaryDocument": ["results.htm", "amendment.htm"], "items": ["2.02,9.01", "2.02"],
        "reportDate": ["2026-10-17", "2026-10-17"],
    }}}


def test_filing_dates_never_become_earnings_dates_and_amendments_preserved():
    evidence = filing_evidence("AAPL", "123", payload(), NOW)
    assert evidence["earnings_status"] == "unknown"
    assert evidence["filings"][0]["amendment"]
    assert len({row["id"] for row in evidence["filings"]}) == 2
    for row in evidence["filings"]:
        assert row["earnings_date"] is None and row["fiscal_period"] is None
        assert row["earnings_timing"] == "unknown"
        assert row["results_item_reported"]
        assert row["source_url"].startswith("https://www.sec.gov/Archives/edgar/data/123/")


@pytest.mark.parametrize("column,value", [
    ("acceptanceDateTime", "2026-10-21T01:00:00Z"), ("acceptanceDateTime", "2026-10-18T20:00:00"),
    ("primaryDocument", "../private.htm"), ("primaryDocument", "https://example.com/doc"),
    ("accessionNumber", "not-accession"), ("filingDate", "2026-02-30"),
    ("filingDate", "2026-10-21"),
    ("reportDate", False), ("reportDate", 0), ("reportDate", None),
    ("reportDate", "20261017"), ("reportDate", "2026-W42-6"), ("items", None),
])
def test_malformed_or_future_evidence_is_partial_not_false_clearance(column, value):
    data = payload()
    data["filings"]["recent"][column][0] = value
    evidence = filing_evidence("AAPL", "123", data, NOW)
    assert evidence["state"] == "partial" and evidence["omitted_records"] == 1
    assert evidence["earnings_status"] == "unknown"


@pytest.mark.parametrize("change", [None, [], {"recent": {}}, {"recent": {"accessionNumber": []}}])
def test_schema_failure_is_not_an_empty_success(change):
    data = payload()
    data["filings"] = change
    with pytest.raises(FilingUnavailable):
        filing_evidence("AAPL", "123", data, NOW)


def test_inconsistent_columns_and_wrong_issuer_fail_closed():
    data = payload()
    data["filings"]["recent"]["form"].pop()
    with pytest.raises(FilingUnavailable):
        filing_evidence("AAPL", "123", data, NOW)
    with pytest.raises(FilingUnavailable):
        filing_evidence("AAPL", "999", payload(), NOW)


@pytest.mark.parametrize('equivalent_zone', [False, True])
def test_identical_duplicate_accession_is_reported_as_partial(equivalent_zone):
    data = payload()
    recent = data['filings']['recent']
    for values in recent.values():values[1] = values[0]
    if equivalent_zone:recent['acceptanceDateTime'][1] = '2026-10-18T16:00:00-04:00'
    evidence = filing_evidence("AAPL", "123", data, NOW)
    assert evidence["state"] == "partial" and evidence["omitted_records"] == 1
    assert len(evidence['filings']) == 1
    assert evidence['earnings_status'] == 'unknown'


@pytest.mark.parametrize('column,value', [
    ('form', '8-K/A'), ('filingDate', '2026-10-19'),
    ('acceptanceDateTime', '2026-10-18T21:00:00Z'), ('primaryDocument', 'other.htm'),
    ('items', '9.01'), ('reportDate', '2026-10-16'),
])
@pytest.mark.parametrize('reverse', [False, True])
def test_conflicting_valid_accession_rows_never_choose_an_order(column, value, reverse):
    data = payload()
    recent = data['filings']['recent']
    for values in recent.values():values[1] = values[0]
    recent[column][1] = value
    if reverse:
        for values in recent.values():values.reverse()
    with pytest.raises(FilingUnavailable, match='^SEC filing accession evidence conflicts$'):
        filing_evidence('AAPL', '123', data, NOW)


def test_conflicting_accessions_have_fixed_private_unavailable_route_feedback():
    from app.us_main import app
    from app.routes import us_filings as api
    from app.us_auth import require_us_user
    data = payload()
    data['filings']['recent']['accessionNumber'][1] = data['filings']['recent']['accessionNumber'][0]
    app.dependency_overrides[require_us_user] = lambda: {'id': 'synthetic-owner'}
    try:
        with patch.object(api.gateway, 'load', AsyncMock(side_effect=lambda symbol: filing_evidence(symbol, '123', data, NOW))):
            response = TestClient(app).get('/api/us/filings?symbol=AAPL')
        assert response.status_code == 503
        assert response.json() == {'detail': 'SEC filing accession evidence conflicts'}
        assert response.headers['cache-control'] == 'private, no-store'
        assert 'authorization' in response.headers['vary'].lower()
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("mapping", [{}, {"0": {"ticker": "AAPL", "cik_str": "bad"}},
    {"0": {"ticker": "AAPL", "cik_str": 123}, "1": {"ticker": "AAPL", "cik_str": 456}}])
def test_missing_or_ambiguous_ticker_is_not_guessed(mapping):
    with pytest.raises(FilingUnavailable):
        issuer_for("AAPL", mapping)


def test_share_classes_can_share_issuer_without_claiming_asset_equivalence():
    mapping = {"0": {"ticker": "GOOG", "cik_str": 123}, "1": {"ticker": "GOOGL", "cik_str": 123}}
    assert issuer_for("GOOG", mapping) == issuer_for("GOOGL", mapping) == "123"


def test_mocked_get_transport_cache_retains_original_retrieval_time():
    requests = []
    def handler(request):
        requests.append(request)
        data = {"0": {"ticker": "AAPL", "cik_str": 123}} if request.url.host == "www.sec.gov" else payload()
        return httpx.Response(200, json=data)
    async def exercise():
        gateway = SecGateway(interval=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            first = await gateway.load("AAPL", client)
            second = await gateway.load("AAPL", client)
        assert first["observed_at"] == second["observed_at"]
    asyncio.run(exercise())
    assert len(requests) == 2 and all(row.method == "GET" for row in requests)
    assert requests[1].url.path == "/submissions/CIK0000000123.json"


@pytest.mark.parametrize("status", [403, 429, 500, 302])
def test_provider_failure_is_sanitized_and_not_cached_as_empty(status):
    async def exercise():
        gateway = SecGateway(interval=0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(status, text="private provider response"))) as client:
            with pytest.raises(FilingUnavailable) as error:
                await gateway.load("AAPL", client)
            assert "private provider" not in str(error.value)
            assert gateway.cache == {}
    asyncio.run(exercise())


def test_missing_service_user_agent_fails_without_network():
    async def exercise():
        with patch("app.services.us_filings.os.getenv", return_value=""):
            with pytest.raises(FilingUnavailable, match="not configured"):
                await SecGateway().load("AAPL")
    asyncio.run(exercise())


@pytest.mark.parametrize('blocked_at', ['lock', 'mapping', 'submissions'])
def test_total_deadline_cancels_wait_and_allows_later_recovery(monkeypatch, blocked_at):
    monkeypatch.setattr('app.services.us_filings.REQUEST_DEADLINE_SECONDS', 0.02)
    async def exercise():
        gateway = SecGateway(interval=0)
        requests, cancelled = [], []
        blocked = asyncio.Event()
        async def handler(request):
            requests.append(request.url.host)
            is_mapping = request.url.host == 'www.sec.gov'
            if (blocked_at == 'mapping' and is_mapping) or (blocked_at == 'submissions' and not is_mapping):
                try:
                    await blocked.wait()
                finally:
                    cancelled.append(True)
            return httpx.Response(200, json={'0': {'ticker': 'AAPL', 'cik_str': 123}} if is_mapping else payload())
        if blocked_at == 'lock':
            await gateway.lock.acquire()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            try:
                with pytest.raises(FilingUnavailable, match='timed out; earnings status remains unknown'):
                    await gateway.load('AAPL', client)
            finally:
                if blocked_at == 'lock':
                    gateway.lock.release()
            if blocked_at == 'lock':
                assert requests == [] and cancelled == []
            else:
                assert cancelled == [True]
                assert not gateway.lock.locked()
            assert all('submissions' not in url for url in gateway.cache)
            blocked.set()
            monkeypatch.setattr('app.services.us_filings.REQUEST_DEADLINE_SECONDS', 1)
            recovered = await gateway.load('AAPL', client)
            assert recovered['earnings_status'] == 'unknown'
            assert recovered['filings']
    asyncio.run(exercise())


def test_caller_cancellation_is_not_relabelled_as_provider_failure():
    async def exercise():
        gateway = SecGateway(interval=0)
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def handler(request):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            task = asyncio.create_task(gateway.load('AAPL', client))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert cancelled.is_set() and not gateway.lock.locked()
            assert gateway.cache == {}
    asyncio.run(exercise())


def test_hosted_route_requires_auth_and_validates_symbol():
    from app.us_main import app
    from app.us_auth import require_us_user
    from app.routes import us_filings as api
    client = TestClient(app)
    assert client.get("/api/us/filings?symbol=AAPL", headers={"Host": "localhost"}).status_code == 401
    app.dependency_overrides[require_us_user] = lambda: {"id": "owner"}
    try:
        assert client.get("/api/us/filings?symbol=../bad").status_code == 422
        with patch.object(api.gateway, "load", AsyncMock(return_value={"symbol": "AAPL", "earnings_status": "unknown"})):
            assert client.get("/api/us/filings?symbol=AAPL").json()["evidence"]["earnings_status"] == "unknown"
        with patch.object(api.gateway, "load", AsyncMock(side_effect=FilingUnavailable("SEC evidence is temporarily unavailable"))):
            assert client.get("/api/us/filings?symbol=AAPL").status_code == 503
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize('agent',['missing-contact','contact@example.test\nsecret','contact@example.test\tsecret',
    'contact@example.test \u00e9','contact@example.test '+('x'*512)])
def test_invalid_sec_operator_header_never_constructs_provider_client(monkeypatch,agent):
    from unittest.mock import patch
    from app.services import us_filings as filings
    import asyncio
    monkeypatch.setenv('SEC_USER_AGENT',agent)
    with patch.object(filings.httpx,'AsyncClient') as client:
        with pytest.raises(filings.FilingUnavailable,match='not configured'):
            asyncio.run(filings.SecGateway().load('AAPL'))
        client.assert_not_called()



def test_empty_sec_report_date_remains_unknown_without_degrading_valid_filing():
    data = payload()
    data["filings"]["recent"]["reportDate"][0] = ""
    evidence = filing_evidence("AAPL", "123", data, NOW)
    assert evidence["state"] == "available"
    assert evidence["omitted_records"] == 0
    filing = next(row for row in evidence["filings"] if row["form"] == "8-K")
    assert filing["report_date"] is None
    assert filing["earnings_date"] is None
    assert filing["fiscal_period"] is None
