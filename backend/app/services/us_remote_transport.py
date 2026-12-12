"""Bound decoded RPC replies before adapters parse or acknowledge them."""
import httpx


MAX_REPLY_BYTES = 16 * 1024 * 1024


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

    Existing client timeouts and redirect policy remain authoritative. This is
    not a total wall-clock deadline. Large collections fail rather than truncate.
    """
    with client.stream('POST', url, headers=headers, json=json) as response:
        body = bytearray()
        # Only success replies and PostgREST's 400 serialization-conflict body
        # need decoding. Other statuses never require a provider body.
        if response.is_success or response.status_code == 400:
            for chunk in response.iter_bytes(65536):
                if len(chunk) > MAX_REPLY_BYTES - len(body):
                    raise ValueError('Remote storage reply exceeds size limit')
                body.extend(chunk)
        # iter_bytes has decoded Content-Encoding. Do not copy encoding headers
        # onto the bounded response and accidentally decompress it a second time.
        return httpx.Response(response.status_code, content=bytes(body), request=response.request)
