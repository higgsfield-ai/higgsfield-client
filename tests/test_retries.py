"""Retries must not create a second paid generation, or lose one already paid for."""

import asyncio
import inspect
import uuid
from functools import partial

import httpx
import pytest

from higgsfield_client import AsyncClient, HiggsfieldClientError, SyncClient
from higgsfield_client.http.retry import NoRetry

LOST_RESPONSES = [
    504,
    httpx.ReadTimeout('timed out'),
    httpx.RemoteProtocolError('server disconnected'),
    httpx.ReadError('connection reset'),
]


class Api:
    """Fake API that follows docs.higgsfield.ai/docs/concepts/idempotency.

    ``submit_faults`` and ``status_faults`` are used up one per call. A submit fault
    happens after the generation was accepted, so the client can't tell it was.
    """

    def __init__(self, submit_faults=(), status_faults=()):
        self.submit_faults = list(submit_faults)
        self.status_faults = list(status_faults)
        self.keys = []
        self.other_posts = 0
        self.status_calls = 0
        self.generations = {}

    def __call__(self, request):
        if request.method == 'GET':
            self.status_calls += 1
            return self.answer(self.status_faults, {
                'status': 'completed', 'request_id': request.url.path.split('/')[2],
            })
        if request.url.path != '/some/model':
            self.other_posts += 1
            return self.answer(self.submit_faults, {})

        key = request.headers.get('Idempotency-Key')
        self.keys.append(key)
        # Without a key every submit is a new generation.
        request_id = self.generations.setdefault(key or object(), str(uuid.uuid4()))
        base = f'https://api.test/requests/{request_id}'
        return self.answer(self.submit_faults, {
            'status': 'queued',
            'request_id': request_id,
            'status_url': f'{base}/status',
            'cancel_url': f'{base}/cancel',
        })

    @staticmethod
    def answer(faults, payload):
        fault = faults.pop(0) if faults else None
        if isinstance(fault, Exception):
            raise fault
        if fault is not None:
            return httpx.Response(fault, json={'detail': 'lost'})
        return httpx.Response(200, json=payload)


@pytest.fixture(params=[False, True], ids=['sync', 'async'])
def sdk(request, monkeypatch):
    asynchronous = request.param
    monkeypatch.setattr('higgsfield_client.http.transport.time.sleep', lambda _: None)

    async def no_sleep(_):
        pass

    monkeypatch.setattr('higgsfield_client.http.transport.asyncio.sleep', no_sleep)

    def call(method, *args, **kwargs):
        value = method(*args, **kwargs)
        return asyncio.run(value) if inspect.isawaitable(value) else value

    def create(api):
        http_client = httpx.AsyncClient if asynchronous else httpx.Client
        monkeypatch.setattr(
            'higgsfield_client.http.client.httpx.' + http_client.__name__,
            partial(http_client, transport=httpx.MockTransport(api)),
        )
        client_class = AsyncClient if asynchronous else SyncClient
        return client_class(base_url='https://api.test', api_key='test:secret'), call

    return create


@pytest.mark.parametrize('fault', LOST_RESPONSES, ids=str)
def test_lost_submit_response_creates_one_generation(sdk, fault):
    api = Api(submit_faults=[fault, fault])
    client, call = sdk(api)

    result = call(client.subscribe, 'some/model', {'prompt': 'a cat'})

    assert result['status'] == 'completed'
    assert len(api.keys) == 3
    assert len(api.generations) == 1
    assert result['request_id'] in api.generations.values()


@pytest.mark.parametrize('fault', LOST_RESPONSES, ids=str)
def test_submit_gives_up_after_three_attempts(sdk, fault):
    api = Api(submit_faults=[fault] * 10)
    client, call = sdk(api)
    expected = type(fault) if isinstance(fault, Exception) else HiggsfieldClientError

    with pytest.raises(expected):
        call(client.submit, 'some/model', {'prompt': 'a cat'})

    assert len(api.keys) == 3
    assert len(api.generations) == 1


def test_each_submit_is_a_new_generation(sdk):
    api = Api()
    client, call = sdk(api)

    for _ in range(2):
        call(client.submit, 'some/model', {'prompt': 'a cat'})

    assert len(api.generations) == 2
    for key in api.keys:
        assert str(uuid.UUID(key)) == key


@pytest.mark.parametrize('method', ['submit', 'subscribe'])
def test_own_key_returns_the_same_generation_across_calls(sdk, method):
    api = Api()
    client, call = sdk(api)

    for _ in range(2):
        call(
            getattr(client, method), 'some/model', {'prompt': 'a cat'},
            idempotency_key='job-42',
        )

    assert api.keys == ['job-42', 'job-42']
    assert len(api.generations) == 1


@pytest.mark.parametrize('fault', LOST_RESPONSES, ids=str)
def test_lost_status_response_does_not_lose_the_generation(sdk, fault):
    api = Api(status_faults=[fault, fault])
    client, call = sdk(api)

    assert call(client.result, 'r1')['status'] == 'completed'


def test_post_without_a_key_is_not_resent_after_a_network_error(sdk):
    api = Api(submit_faults=[httpx.ReadTimeout('timed out')])
    client, call = sdk(api)

    with pytest.raises(httpx.ReadTimeout):
        call(client.cancel, 'r1')

    assert api.other_posts == 1


def test_no_retry_strategy_also_covers_network_errors(sdk):
    api = Api(submit_faults=[httpx.ReadTimeout('timed out')])
    client, call = sdk(api)
    client._transport._retry_strategy = NoRetry()

    with pytest.raises(httpx.ReadTimeout):
        call(client.submit, 'some/model', {'prompt': 'a cat'})

    assert len(api.keys) == 1
