"""Http server test cases."""

import sys
import re
import asyncio
import unittest
import h11
import warnings
from http import HTTPStatus
from unittest import mock

# Load the tests in the order they are declared.
from . import load_ordered_tests as load_tests

from . import (requires_resources, find_in_logs, search_in_logs,
               LoggingIsolatedAsyncioTestCase, add_delay_to_asyncio_wait_for)
from .stubs.streams import run_curl, play_track
from .stubs.parec_proc import BLKSIZE
from .stubs.pa_dlna import new_renderer, Renderer, ControlPoint
from ..encoders import FFMpegEncoder, L16Encoder
from ..http_server import HTTPServer, Track, H11Wrapper

async def start_http_server(allow_from=True):
    renderer = await new_renderer('audio/mp3')

    # Start the http server.
    control_point = renderer.control_point
    http_server = HTTPServer(control_point,
                             renderer.root_device.local_ipaddress,
                             control_point.port)
    if allow_from:
        http_server.allow_from(renderer.root_device.peer_ipaddress)
    asyncio.create_task(http_server.run(), name='http_server')
    await http_server.startup

    # Tests using that function fail randomly on GitLab and Python 3.11 with
    # the curl error:
    #   CURLE_COULDNT_CONNECT (7) Failed to connect() to host or proxy.
    # When the http_server.startup future is done, the Server._start_serving()
    # method of asyncio's base_events module has added the socket to the
    # asyncio loop, but the http server is not yet ready to accept
    # connections. Therefore we wait some loop iterations.
    for i in range(10):
        await asyncio.sleep(0)

    return renderer

@requires_resources('curl')
class PlayTrackTests(LoggingIsolatedAsyncioTestCase):
    """Playing a track test cases."""

    async def play_track(self, mime_type, transactions,
                    wait_for_completion=True, skip_wait_unixserver=False):
        return await play_track(mime_type, transactions, wait_for_completion,
                                self.logging_output, skip_wait_unixserver)

    @add_delay_to_asyncio_wait_for()
    async def test_play_mp3(self):
        transactions = ['ignore', 16 * BLKSIZE]
        curl_task, renderer = await self.play_track('audio/mp3', transactions)

        assert not isinstance(renderer.encoder, FFMpegEncoder)
        await renderer.stream_sessions.stop_track()
        await renderer.stream_sessions.processes.close()
        returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

        # Issue #5:
        # 'The parec command line length keeps increasing at each new track'.
        self.assertEqual(renderer.control_point.parec_cmd,
                         ControlPoint().parec_cmd + ['None'])

    @add_delay_to_asyncio_wait_for()
    async def test_play_aiff(self):
        transactions = ['ignore', 16 * BLKSIZE]
        curl_task, renderer = await self.play_track('audio/aiff', transactions)

        assert isinstance(renderer.encoder, FFMpegEncoder)
        await renderer.stream_sessions.stop_track()
        await renderer.stream_sessions.processes.close()
        returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    @add_delay_to_asyncio_wait_for()
    async def test_play_aiff_255(self):
        # Test that an FFMpegEncoder encoder exiting with an exit_status of
        # 255 is reported as 'Terminated'.
        transactions = ['FFMpegEncoder', 16 * BLKSIZE]
        curl_task, renderer = await self.play_track('audio/aiff', transactions)

        assert isinstance(renderer.encoder, FFMpegEncoder)
        await renderer.stream_sessions.processes.encoder_task
        await renderer.stream_sessions.processes.close()
        returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))
        self.assertTrue(find_in_logs(self.logging_output, 'http',
                                'Exit status of encoder process: Terminated'))
        self.assertTrue(find_in_logs(self.logging_output, 'encoder',
                                'encoder stub return_code: 255'))

    @add_delay_to_asyncio_wait_for()
    async def test_play_l16(self):
        # Test playing track with no encoder.
        mime_type = 'audio/l16;rate=44100;channels=2'
        transactions = ['ignore', 16 * BLKSIZE]
        curl_task, renderer = await self.play_track(mime_type, transactions)

        assert isinstance(renderer.encoder, L16Encoder)
        await renderer.stream_sessions.processes.parec_task
        await renderer.stream_sessions.processes.close()
        returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    @add_delay_to_asyncio_wait_for()
    async def test_close_session(self):
        transactions = ['ignore', 16 * BLKSIZE]
        curl_task, renderer = await self.play_track('audio/mp3', transactions)

        await renderer.stream_sessions.close_session()
        returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    @add_delay_to_asyncio_wait_for()
    async def test_partial_read(self):
        # Check use of IncompleteReadError in Track.write_track().
        data_size = 16 * BLKSIZE + 1
        transactions = ['dont_sleep', data_size]
        curl_task, renderer = await self.play_track('audio/mp3', transactions)

        await renderer.stream_sessions.processes.encoder_task
        await renderer.stream_sessions.processes.close()
        returncode, length = await curl_task

        self.assertEqual(returncode, 0)
        self.assertEqual(length, sum(transactions[1:]))

    @add_delay_to_asyncio_wait_for()
    async def test_ConnectionError(self):
        async def no_more_processes():
            while True:
                if renderer.stream_sessions.processes is None:
                    break
                await asyncio.sleep(0.1)

        with mock.patch.object(Track, 'write_track') as wtrack:
            wtrack.side_effect = ConnectionError()
            curl_task, renderer = await self.play_track('audio/mp3',
                ['ignore', BLKSIZE], wait_for_completion=False)
            returncode, length = await curl_task

            await asyncio.wait_for(no_more_processes(), 1.0)

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
                        re.compile('HTTP socket is closed: ConnectionError')))

    @add_delay_to_asyncio_wait_for()
    async def test_Exception(self):
        with mock.patch.object(Track, 'write_track') as wtrack:
            wtrack.side_effect = RuntimeError()
            curl_task, renderer = await self.play_track('audio/mp3',
                ['ignore', BLKSIZE], wait_for_completion=False)
            returncode, length = await curl_task

            # Sleep to let the logger in the log_unhandled_exception decorator
            # log the exception before asyncio termination. Otherwise the
            # log message is printed on stderr after the unittest test has
            # terminated. Using asyncSetUp() and asyncTearDown() does not help.
            await asyncio.sleep(0.5)

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
                                       re.compile(r'RuntimeError\(\)')))

    @add_delay_to_asyncio_wait_for()
    async def test_disable_with_encoder(self):
        with mock.patch.object(Renderer, 'disable_root_device') as disable:
            curl_task, renderer = await self.play_track('audio/mp3', ['OSError'])
            returncode, length = await curl_task

            await renderer.stream_sessions.processes.encoder_task
            disable.assert_called_once()
            await renderer.close()

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(find_in_logs(self.logging_output, 'http',
                                     'Exit status of encoder process: 1'))

    @add_delay_to_asyncio_wait_for()
    async def test_disable_with_parec(self):
        with mock.patch.object(Renderer, 'disable_root_device') as disable:
            mime_type = 'audio/l16;rate=44100;channels=2'
            curl_task, renderer = await self.play_track(mime_type, ['OSError'])

            await renderer.stream_sessions.processes.parec_task
            await renderer.close()
            returncode, length = await curl_task
            disable.assert_called_once()

        self.assertEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(find_in_logs(self.logging_output, 'http',
                                     'Exit status of parec process: 1'))

    async def test_shutdown_cancelled(self):
        task_name = 'track_test'
        with mock.patch.object(
                H11Wrapper, 'shutdown_and_clean_up') as h11_shutdown:
            h11_shutdown.side_effect = asyncio.CancelledError()
            h11_wrapper = H11Wrapper(None, None)
            track = Track(None, h11_wrapper, task_name)
            task = asyncio.create_task(track.shutdown())
            await asyncio.wait_for(task, timeout=1)

        self.assertTrue(find_in_logs(self.logging_output, 'http',
                        f'{task_name}: Got CancelledError at Track shutdown'))

    @add_delay_to_asyncio_wait_for()
    async def _h11_send_exception(self):

        async def next_event(h11_wrapper):
            # Create the context manager.
            ctx_mgr_write = mock.patch.object(h11_wrapper.writer, 'write')

            # Start the context manager to yield a MagicMock.
            mock_write = ctx_mgr_write.start()
            mock_write.side_effect = exception
            return await _next_event(h11_wrapper)

        _next_event = H11Wrapper.next_event
        ctx_mgr_write = None

        for item in (
                (asyncio.CancelledError,
                                r'H11Wrapper.send\(\) got CancelledError'),
                (ConnectionError, r'H11Wrapper.send\(\): ConnectionError'),
                          ):
            with self.subTest(item=item):
                exception, error_msg = item
                with mock.patch.object(H11Wrapper, 'next_event', next_event):
                    # Play the track with no encoder.
                    mime_type = 'audio/l16;rate=44100;channels=2'
                    transactions = ['ignore', BLKSIZE]
                    http_server, http_server_t = await self.play_track(
                        mime_type, transactions, skip_wait_unixserver=True)

                    try:
                        regexp = await asyncio.wait_for(
                            self.has_error_in_logs('http', error_msg), 1)
                    except TimeoutError:
                        regexp = None

                if ctx_mgr_write is not None:
                    ctx_mgr_write.stop()

                http_server.close()

                # This is required in Python versions 3.12 and 3.13.
                # Otherwise the test hangs forever after having printed 'ok'.
                await asyncio.sleep(0)
                http_server_t.cancel()

                self.assertTrue(regexp is not None)

    async def test_h11_send_exception(self):

        ignore_warnings = (sys.version_info[:2] in ((3,12), (3,13)))
        try:
            if ignore_warnings:
                warnings.simplefilter('ignore', category=ResourceWarning)

            await self._h11_send_exception()
        finally:
            if ignore_warnings:
                warnings.simplefilter('default', category=ResourceWarning)

@requires_resources('curl')
class HTTPServerTests(LoggingIsolatedAsyncioTestCase):
    """Http server test cases."""

    def skip_if_curl_cannot_connect(self, returncode):
        # Curl fails to connect to the http server under the following
        # conditions:
        #   - only when run with coverage.py
        #   - only on Python 3.11
        #   - on GitLab CI/CD
        if returncode == 7:
            self.skipTest('CURLE_COULDNT_CONNECT (7) Failed to connect() to'
                          ' host or proxy')

    @add_delay_to_asyncio_wait_for()
    async def test_not_allowed(self):
        renderer = await start_http_server(allow_from=False)

        # Start curl.
        curl_task = asyncio.create_task(run_curl(renderer.current_uri))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertNotEqual(returncode, 0)
        self.assertEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
                                    re.compile('Discarded.*not allowed')))

    @add_delay_to_asyncio_wait_for()
    async def test_renderer_not_found(self):
        renderer = await start_http_server()

        # Start curl.
        curl_task = asyncio.create_task(run_curl(
                                            renderer.current_uri + 'fff'))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
                            re.compile('Cannot find a matching renderer')))

    @add_delay_to_asyncio_wait_for()
    async def test_http_version(self):
        renderer = await start_http_server()

        # Start curl.
        curl_task = asyncio.create_task(run_curl(renderer.current_uri,
                                                 http_version='http1.0'))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
                                    re.compile('Http error: 505')))

    @add_delay_to_asyncio_wait_for()
    async def test_is_playing(self):
        renderer = await start_http_server()
        renderer.stream_sessions.is_playing = True

        # Start curl.
        curl_task = asyncio.create_task(run_curl(renderer.current_uri))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.skip_if_curl_cannot_connect(returncode)
        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
            re.compile('Cannot start DLNATest.* stream .already running')))

    @add_delay_to_asyncio_wait_for()
    async def test_None_nullsink(self):
        renderer = await start_http_server()
        renderer.nullsink = None

        # Start curl.
        curl_task = asyncio.create_task(run_curl(renderer.current_uri))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.skip_if_curl_cannot_connect(returncode)
        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(search_in_logs(self.logging_output, 'http',
                            re.compile('DLNATest.* temporarily disabled')))

    @add_delay_to_asyncio_wait_for()
    async def test_HEAD_method(self):
        renderer = await start_http_server()

        # Start curl.
        curl_task = asyncio.create_task(run_curl(renderer.current_uri,
                                                 extra_args=['--head']))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(find_in_logs(self.logging_output, 'http',
                                     'HTTP/1.1 HEAD request from 127.0.0.1'))

    @add_delay_to_asyncio_wait_for()
    async def test_POST_method(self):
        renderer = await start_http_server()

        # Start curl.
        curl_task = asyncio.create_task(run_curl(renderer.current_uri,
                                extra_args=['--data-raw', 'Hello there']))
        returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertTrue(find_in_logs(self.logging_output, 'http',
                                     f'Http error: {HTTPStatus.BAD_REQUEST}'))

    @add_delay_to_asyncio_wait_for()
    async def test_next_event_exception(self):
        with mock.patch.object(H11Wrapper, 'next_event') as next_event:
            next_event.side_effect = h11.RemoteProtocolError('Forbidden',
                                    error_status_hint=HTTPStatus.FORBIDDEN)
            renderer = await start_http_server()

            # Start curl.
            curl_task = asyncio.create_task(run_curl(renderer.current_uri,))
            returncode, length = await asyncio.wait_for(curl_task, timeout=1)

        self.assertEqual(returncode, 0)
        self.assertNotEqual(length, 0)
        self.assertTrue(find_in_logs(self.logging_output,
                'http', f'Http error: {HTTPStatus.FORBIDDEN} - Forbidden'))

if __name__ == '__main__':
    unittest.main(verbosity=2)
