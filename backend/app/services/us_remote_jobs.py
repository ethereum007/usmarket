"""Durable status observations; this is not a distributed worker lease."""
import os
import re
from datetime import datetime, timezone
import httpx
from fastapi import HTTPException
from app.config import settings
from app.services.us_json import same_value
from app.services.us_remote_transport import post, parse_reply
from app.services.us_target import dedicated_supabase_origin
from app.services.us_publication import validate, content


def enabled():
    mode = os.environ.get('US_JOB_STORE', 'local')
    if mode not in {'local','supabase'}:
        raise HTTPException(503, 'US job storage is not configured')
    if mode == 'supabase' and os.environ.get('US_RESEARCH_STORE') != 'supabase':
        raise HTTPException(503, 'Remote jobs require remote research storage')
    return mode == 'supabase'


def public_observation(row, expected_id=None):
    if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not row['id']:
        raise ValueError('Invalid job identity')
    if expected_id is not None and row['id'] != expected_id:
        raise ValueError('Mismatched job identity')
    if row.get('state') not in {'queued','running','completed','failed','interrupted'}:
        raise ValueError('Invalid job state')
    result = {key:row[key] for key in ('id','state','updated_at') if key in row}
    if not isinstance(row.get('updated_at'), str):
        raise ValueError('Missing observation time')
    observed = datetime.fromisoformat(row['updated_at'].replace('Z', '+00:00'))
    if observed.utcoffset() is None:
        raise ValueError('Unzoned observation time')
    result['updated_at'] = observed.astimezone(timezone.utc).isoformat()
    if row['state'] == 'completed':
        if not isinstance(row.get('package_id'), str) or not re.fullmatch('[a-f0-9]{64}', row['package_id']):
            raise ValueError('Invalid package identity')
        result['package_id'] = row['package_id']
    if row['state'] == 'interrupted':
        result['completion_unknown'] = True
        result['error'] = 'Refresh interrupted; completion is unknown. Check saved research before retrying.'
    if row['state'] == 'failed':
        result['error'] = 'Research refresh failed; saved research remains available'
    return result


def execute(action, token, job_id=None, payload=None):
    if not token or not dedicated_supabase_origin(settings.SUPABASE_URL) or not settings.SUPABASE_ANON_KEY:
        raise HTTPException(503, 'US remote job storage is not configured')
    body = {'action':action}
    if job_id is not None:
        body['job_id'] = job_id
    if payload is not None:
        body['job_payload'] = {k:v for k,v in payload.items() if k in {'id','state','package_id'}}
    endpoint = 'us_job_store'
    if action == 'publish':
        endpoint = 'us_job_publish'
        body = {'job_id':job_id, 'package_payload':payload}
    if action == 'interrupt':
        endpoint = 'us_job_interrupt'
        body = {'job_id':job_id}
    try:
        if action == 'publish':
            validate(payload)
        with httpx.Client(timeout=10, follow_redirects=False) as client:
            response = post(client, settings.SUPABASE_URL.rstrip('/')+'/rest/v1/rpc/'+endpoint,
                headers={'Authorization':'Bearer '+token,'apikey':settings.SUPABASE_ANON_KEY},json=body)
        if response.status_code == 409:
            raise HTTPException(409, 'Refresh status changed; check saved research before retrying')
        response.raise_for_status()
        result = parse_reply(response)
        if action == 'publish':
            if not isinstance(result,dict) or not isinstance(result.get('package'),dict):
                raise ValueError('Unconfirmed publication')
            validate(result['package'])
            if not same_value(content(result['package']), content(payload)):
                raise ValueError('Unconfirmed research identity')
            observation = public_observation(result.get('job'),job_id)
            if observation['state'] != 'completed' or observation['package_id'] != payload['id']:
                raise ValueError('Unconfirmed completion')
            return observation
        if action == 'list':
            valid = isinstance(result,list) and len(result)<=20 and all(isinstance(row,dict) for row in result)
        else:
            valid = isinstance(result,dict) or (action=='get' and result is None)
        if not valid:
            raise ValueError()
        if action == 'list':
            observations = [public_observation(row) for row in result]
            identities = [row['id'] for row in observations]
            if len(set(identities)) != len(identities):
                raise ValueError('Duplicate refresh observations')
            if sum(row['state'] in {'queued', 'running'} for row in observations) > 1:
                raise ValueError('Conflicting active refresh observations')
            return observations
        observation = None if result is None else public_observation(result, job_id)
        if action == 'interrupt' and observation['state'] not in {'completed','failed','interrupted'}:
            raise ValueError('Unconfirmed interruption')
        if action == 'save':
            if observation['state'] != payload['state']:
                raise ValueError('Unconfirmed job transition')
            if payload['state'] == 'completed' and observation['package_id'] != payload.get('package_id'):
                raise ValueError('Unconfirmed completion identity')
        return observation
    except (httpx.HTTPError, ValueError, TypeError, OverflowError, RecursionError):
        raise HTTPException(503, 'Refresh status storage is temporarily unavailable') from None
