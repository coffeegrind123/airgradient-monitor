# stdlib unittest only (no deps). Run with: python3 -m unittest discover -s tests
import http.client
import io
import json
import os
import sys
import threading
import time
import unittest
from http import HTTPStatus
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import server  # noqa: E402


class FakeCursor:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, dictionary=False):
        return self._cursor

    def commit(self):
        pass

    def close(self):
        pass


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def start_server():
    httpd = server.make_server(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, httpd.server_address[1]


def get(port, path, timeout=10):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    conn.request('GET', path)
    resp = conn.getresponse()
    body = resp.read()
    conn.close()
    return resp.status, body


class LogMessageTest(unittest.TestCase):
    def test_log_error_with_httpstatus_does_not_raise(self):
        # send_error -> log_error("code %d, message %s", HTTPStatus.NOT_FOUND, ...)
        h = server.ProxyHandler.__new__(server.ProxyHandler)
        h.client_address = ('127.0.0.1', 0)
        h.requestline = 'GET /favicon.ico HTTP/1.1'
        with mock.patch('sys.stderr', new_callable=io.StringIO):
            h.log_error('code %d, message %s', HTTPStatus.NOT_FOUND, 'File not found')

    def test_missing_file_returns_404(self):
        httpd, port = start_server()
        try:
            with mock.patch('sys.stderr', new_callable=io.StringIO):
                status, _ = get(port, '/no-such-file.ico')
            self.assertEqual(status, 404)
        finally:
            httpd.shutdown()


class HistoryTest(unittest.TestCase):
    def test_filters_by_requested_sensor(self):
        cur = FakeCursor()
        with mock.patch.object(server, 'get_db', return_value=FakeConn(cur)):
            server.query_history(8, 'airgradient:abc')
        sql, params = cur.executed[0]
        self.assertIn('sensor_id = %s', sql)
        self.assertEqual(params[0], 'airgradient:abc')

    def test_all_time_filters_by_requested_sensor(self):
        cur = FakeCursor()
        with mock.patch.object(server, 'get_db', return_value=FakeConn(cur)):
            server.query_history(0, 'airgradient:abc')
        sql, params = cur.executed[0]
        self.assertIn('sensor_id = %s', sql)
        self.assertEqual(params, ('airgradient:abc',))

    def test_bad_hours_returns_400(self):
        httpd, port = start_server()
        try:
            with mock.patch('sys.stderr', new_callable=io.StringIO):
                status, body = get(port, '/api/history?hours=abc')
            self.assertEqual(status, 400)
            self.assertIn('error', json.loads(body))
        finally:
            httpd.shutdown()


class ConcurrencyTest(unittest.TestCase):
    def test_slow_sensor_does_not_block_other_requests(self):
        def slow_urlopen(*a, **kw):
            time.sleep(3)
            raise server.urllib.error.URLError('timed out')

        httpd, port = start_server()
        try:
            with mock.patch.object(server.urllib.request, 'urlopen', side_effect=slow_urlopen), \
                    mock.patch.object(server, 'get_db', return_value=FakeConn(FakeCursor())), \
                    mock.patch('sys.stderr', new_callable=io.StringIO):
                slow = threading.Thread(target=get, args=(port, '/api/measures/current'))
                slow.start()
                time.sleep(0.3)
                t0 = time.time()
                status, _ = get(port, '/api/history?hours=8')
                elapsed = time.time() - t0
                slow.join()
            self.assertEqual(status, 200)
            self.assertLess(elapsed, 1.0)
        finally:
            httpd.shutdown()


class CollectorTest(unittest.TestCase):
    def setUp(self):
        server.sensor_registry.clear()

    def test_collect_registers_sensor_missed_at_startup(self):
        payload = json.dumps({'serialno': 'abc123', 'model': 'I-9PSL', 'rco2': 500}).encode()
        stored = []
        with mock.patch.object(server.urllib.request, 'urlopen', return_value=FakeResp(payload)), \
                mock.patch.object(server, 'store_reading', side_effect=lambda d, sid: stored.append(sid)), \
                mock.patch('sys.stdout', new_callable=io.StringIO):
            server.collect_once('10.0.0.5')
        self.assertEqual(server.sensor_registry, {'airgradient:abc123': '10.0.0.5'})
        self.assertEqual(stored, ['airgradient:abc123'])

    def test_collect_survives_unreachable_sensor(self):
        with mock.patch.object(server.urllib.request, 'urlopen',
                               side_effect=server.urllib.error.URLError('timed out')), \
                mock.patch('sys.stdout', new_callable=io.StringIO):
            server.collect_once('10.0.0.5')
        self.assertEqual(server.sensor_registry, {})


if __name__ == '__main__':
    unittest.main()
