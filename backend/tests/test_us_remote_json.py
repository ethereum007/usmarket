"""Malformed remote storage JSON must not confirm data or escape fixed feedback."""
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from app.services import swing_repository, us_remote_plans, us_remote_research, us_remote_jobs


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
