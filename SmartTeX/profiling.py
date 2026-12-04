import json
import logging
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from uuid import uuid4

from asgiref.sync import iscoroutinefunction
from django.utils.decorators import sync_and_async_middleware


logger = logging.getLogger(__name__)
request_id = ContextVar('profiling_request_id', default=None)


def elapsed_ms(started):
    return round((perf_counter() - started) * 1000, 3)


def log_timing(event, **fields):
    logger.info('smarttex_timing %s', json.dumps({
        'event': event,
        'request_id': request_id.get(),
        **fields,
    }))


@contextmanager
def measure_stage(timings, stage):
    if timings is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        timings[stage] = elapsed_ms(started)


@contextmanager
def profile_request(request):
    if not request.path_info.startswith(('/api/', '/projects/')):
        yield None
        return
    token = request_id.set(uuid4().hex)
    try:
        yield perf_counter()
    finally:
        request_id.reset(token)


def finish_request(request, response, started):
    if started is not None:
        duration = elapsed_ms(started)
        timing = f'smarttex;dur={duration}'
        if existing := response.get('Server-Timing'):
            timing = f'{existing}, {timing}'
        response['Server-Timing'] = timing
        response['X-SmartTeX-Request-ID'] = request_id.get()
        match = request.resolver_match
        log_timing('http', method=request.method, route=match.route if match else None,
                   status=response.status_code, duration_ms=duration)
    return response


@sync_and_async_middleware
def request_timing(get_response):
    if iscoroutinefunction(get_response):
        async def middleware(request):
            with profile_request(request) as started:
                response = await get_response(request)
                return finish_request(request, response, started)
    else:
        def middleware(request):
            with profile_request(request) as started:
                response = get_response(request)
                return finish_request(request, response, started)
    return middleware
