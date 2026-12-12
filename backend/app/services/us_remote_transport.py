"""Bound decoded RPC replies before adapters parse or acknowledge them."""
import httpx
from time import monotonic


MAX_REPLY_BYTES = 16 * 1024 * 1024
REPLY_BUDGET_SECONDS = 30.0


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate remote storage response field')
        result[key] = value
    return result


def parse_reply(response):
    """Require one interpretation of every object before adapter validation."""
    return response.json(object_pairs_hook=_unique_fields)


def post(client, url, *, headers, json):
    """Retain at most 16 MiB; transport/decompressor internals are not bounded here.

    A cooperative elapsed-time budget is checked between received chunks.
    Blocking transport/decompression still relies on existing client timeouts;
    this is not a hard wall-clock bound. Collections fail rather than truncate.
    """
    deadline = monotonic() + REPLY_BUDGET_SECONDS
    def check_time():
        if monotonic() >= deadline:
            raise ValueError('Remote storage reply exceeds time budget')
    with client.stream('POST', url, headers=headers, json=json) as response:
        check_time()
        body = bytearray()
        # Only success replies and PostgREST's 400 serialization-conflict body
        # need decoding. Other statuses never require a provider body.
        if response.is_success or response.status_code == 400:
            # Do not wait for a 64 KiB aggregate: small decoded chunks must
            # reach the elapsed-time check even when bytes arrive slowly.
            for chunk in response.iter_bytes():
                check_time()
                if len(chunk) > MAX_REPLY_BYTES - len(body):
                    raise ValueError('Remote storage reply exceeds size limit')
                body.extend(chunk)
        check_time()
        # iter_bytes has decoded Content-Encoding. Do not copy encoding headers
        # onto the bounded response and accidentally decompress it a second time.
        return httpx.Response(response.status_code, content=bytes(body), request=response.request)
