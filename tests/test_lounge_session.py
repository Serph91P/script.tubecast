"""Offline DIAL and Lounge replay; only HTTP transport and Kodi I/O are doubled."""
import io
import json
from hashlib import sha256
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit
from wsgiref.util import setup_testing_defaults

import pytest
import requests
from bottle import Bottle

from resources.lib.tubecast.youtube import app


SECRET = 'fixture-secret+/='
TOKEN = 'fixture-lounge-token'
SCREEN = 'fixture-screen-id'
PHONE = {'id': 'fixture-phone', 'name': 'Fixture Phone'}


def reply(body=b'', status=200):
    response = requests.Response()
    response.status_code = status
    response._content = body.encode() if isinstance(body, str) else body
    response._content_consumed = True
    return response


def frame(*commands):
    body = json.dumps(commands, ensure_ascii=False, separators=(',', ':'))
    return f'{len(body.encode("utf-16-le")) // 2}\n{body}'


def bind(sid='fixture-SID', session='fixture-gsessionid'):
    return reply(frame([0, ['c', sid, '', 8]], [1, ['S', session]]))


def wrong_frame_size(delta):
    length, body = bind().text.split('\n', 1)
    return reply(f'{int(length) + delta}\n{body}')


def dial_request(dial, method, path='/apps/YouTube'):
    data = urlencode({'pairingCode': 'fixture-pairing-code'}).encode() if method == 'POST' else b''
    environ = {}
    setup_testing_defaults(environ)
    environ.update(REQUEST_METHOD=method, PATH_INFO=path, CONTENT_LENGTH=str(len(data)),
                   CONTENT_TYPE='application/x-www-form-urlencoded', **{'wsgi.input': io.BytesIO(data)})
    statuses = []
    body = b''.join(dial(environ, lambda status, headers, exc_info=None: statuses.append(int(status.split()[0]))))
    return statuses[0], body


@pytest.fixture
def receiver(monkeypatch):
    dial = Bottle()
    cast = app.YoutubeCastV1(dial)
    traffic = []
    outcomes = {
        'generate_screen_id': [reply(json.dumps({'screenId': SCREEN, 'screenIdSecret': SECRET}))],
        'get_lounge_token_batch': [reply(json.dumps({'screens': [{'loungeToken': TOKEN}]}))],
        'bind': [bind()],
        'register_pairing_code': [reply(status=204)],
        'get_pairing_code': [reply('123456789012')],
    }

    def request(method, url, *, params=None, data=None, **kwargs):
        prepared = requests.Request(method, url, params=params, data=data).prepare()
        location = urlsplit(prepared.url)
        endpoint = location.path.rsplit('/', 1)[-1]
        traffic.append((method, endpoint, parse_qs(location.query), data))
        assert outcomes[endpoint], f'unexpected {method} {endpoint}'
        response = outcomes[endpoint].pop(0)
        if isinstance(response, Exception):
            raise response
        response.url = prepared.url
        return response

    monkeypatch.setattr(cast.session, 'request', request)
    monkeypatch.setattr(app.threading.Thread, 'start', lambda self: None)
    monkeypatch.setattr(app, 'get_setting_as_bool', lambda key: True)
    monkeypatch.setattr(app.kodibrigde, 'remote_connected', Mock())
    monkeypatch.setattr(app.kodibrigde.utils, 'get_setting_as_int', lambda key: 0)
    monkeypatch.setattr(app.kodibrigde.utils, 'get_setting_as_bool', lambda key: key == 'phone-profiles')
    monkeypatch.setattr(app.kodibrigde, '_supports_profile_routing', lambda: True)
    player = Mock()
    player.isPlaying.return_value = False
    monkeypatch.setattr(app, 'CastPlayer', lambda **kwargs: player)
    cast.volume_monitor = Mock()
    return cast, dial, traffic, outcomes


def test_dial_replay_switches_videos_on_the_same_profile(receiver, caplog):
    cast, dial, traffic, outcomes = receiver
    outcomes['bind'] += [reply(frame(
        [4, ['remoteConnected', PHONE]],
        [5, ['setPlaylist', {'listId': 'one', 'videoIds': 'video-one', 'currentIndex': '0', 'currentTime': '3'}]],
        [6, ['setPlaylist', {'listId': 'two', 'videoIds': 'video-two', 'currentIndex': '0'}]],
        [7, ['getNowPlaying']],
    )), reply(), reply()]

    with caplog.at_level('DEBUG', logger=app.logger.name):
        assert dial_request(dial, 'POST')[0] == 201
        assert b'<state>running</state>' in dial_request(dial, 'GET')[1]
        cast.listener._listen()

    assert [endpoint for _, endpoint, _, _ in traffic] == [
        'generate_screen_id', 'get_lounge_token_batch', 'bind', 'register_pairing_code', 'bind', 'bind', 'bind',
    ]
    assert traffic[0][2]['enable_screen_id_secret_generation'] == ['true']
    assert traffic[1][3] == {'screen_ids': SCREEN}
    for index in (2, 4, 5, 6):
        query = traffic[index][2]
        assert query['screenIdSecret'] == [SECRET]
        assert query['screenId'] == [SCREEN]
        assert query['enforce_screen_id_secret_validation'] == ['true']
        assert query['loungeIdToken'] == [TOKEN]
        assert query['mdxVersion'] == ['2']
    initial, receive, first_send, last_send = [traffic[i][2] for i in (2, 4, 5, 6)]
    assert initial['CVER'] == ['1']
    assert not {'SID', 'gsessionid', 'AID'}.intersection(initial)
    for query in (receive, first_send, last_send):
        assert query['SID'] == ['fixture-SID'] and query['gsessionid'] == ['fixture-gsessionid']
    assert receive['RID'] == ['rpc'] and receive['TYPE'] == ['xmlhttp'] and receive['AID'] == ['3']
    assert [int(q['RID'][0]) for q in (initial, first_send, last_send)] == list(
        range(int(initial['RID'][0]), int(initial['RID'][0]) + 3))
    assert [traffic[i][3]['ofs'] for i in (5, 6)] == ['0', '1']
    assert last_send['AID'] == ['7'] and traffic[6][3]['req0_videoId'] == 'video-two'
    assert traffic[3][3]['screenIdSecret'] == SECRET
    assert traffic[3][3]['screenId'] == SCREEN
    assert traffic[3][3]['pairing_code'] == 'fixture-pairing-code'
    assert traffic[3][3]['enforce_screen_id_secret_validation'] == 'true'
    app.kodibrigde.remote_connected.assert_called_once_with(PHONE['name'])
    urls = [parse_qs(urlsplit(call.args[0]).query) for call in cast.player.play_from_youtube.call_args_list]
    assert [q['video_id'] for q in urls] == [['video-one'], ['video-two']]
    assert [q['cast_device'] for q in urls] == [[sha256(PHONE['id'].encode()).hexdigest()]] * 2
    for private in (SECRET, TOKEN, 'fixture-SID', 'fixture-gsessionid', 'fixture-pairing-code'):
        assert private not in caplog.text
    assert dial_request(dial, 'DELETE', '/apps/YouTube/run')[0] == 200
    assert b'<state>stopped</state>' in dial_request(dial, 'GET')[1]


def test_manual_pairing_sends_screen_secret(receiver):
    cast, _, traffic, _ = receiver
    assert cast.pair() == '123-456-789-012'
    assert cast.listener.ssdp is False
    form = traffic[-1][3]
    assert form['screen_id'] == form['screenId'] == SCREEN
    assert form['screenIdSecret'] == SECRET
    assert form['enforce_screen_id_secret_validation'] == 'true'
    assert form['lounge_token'] == TOKEN


@pytest.mark.parametrize('bad_bind,diagnostic', [
    (reply('fixture-private-body', 403), 'HTTP 403'),
    (reply('<html>fixture-private-body</html>'), 'invalid session'),
    (reply(frame([0, ['c', 'fixture-private-body', '', 8]])), 'invalid session'),
    (reply(frame([0, ['c', 'fixture-private-body', '', 8]], [1, ['S', {}]])), 'invalid session'),
    (reply('<html>' + frame([0, ['c', 'fixture-private-body', '', 8]], [1, ['S', 'fake']]) + '</html>'), 'invalid session'),
    (reply(frame([0, ['c', 'fixture-private-body', '', 8]], [1, ['S', 'fake']])[:-1]), 'invalid session'),
    (wrong_frame_size(10), 'invalid session'),
    (wrong_frame_size(-1), 'invalid session'),
    (reply(bind().text + frame([2, ['remoteConnected', PHONE]], [3, ['remoteConnected', None]])), 'invalid session'),
    (reply(bind().text + frame([2, ['remoteDisconnected', {}]])), 'invalid session'),
    (reply(bind().text + frame([2, ['loungeStatus', {'devices': 'fixture-private-body'}]])), 'invalid session'),
    (reply(bind().text + frame([2, ['setPlaylist', None]])), 'invalid session'),
])
def test_invalid_initial_bind_never_starts_listener(receiver, caplog, bad_bind, diagnostic):
    cast, dial, traffic, outcomes = receiver
    outcomes['bind'] = [bad_bind]
    with caplog.at_level('DEBUG', logger=app.logger.name):
        assert dial_request(dial, 'POST')[0] == 502
    assert traffic[-1][1] == 'bind'
    assert cast.listener is None
    assert cast.sid is cast.gsessionid is cast.lounge_token is cast.connected_client is cast.player is None
    assert not cast._profile_senders
    remote_connected = app.kodibrigde.remote_connected
    assert isinstance(remote_connected, Mock)
    remote_connected.assert_not_called()
    assert b'<state>stopped</state>' in dial_request(dial, 'GET')[1]
    assert diagnostic in caplog.text
    assert not any(private in caplog.text for private in ('fixture-private-body', TOKEN, SECRET, 'fixture-pairing-code'))


def test_dial_accepts_multiple_exact_frames_with_non_ascii_name(receiver):
    cast, dial, _, outcomes = receiver
    phone = {**PHONE, 'name': 'Téléphone 📱'}
    outcomes['bind'] = [reply(bind().text + frame([2, ['remoteConnected', phone]])), reply()]
    assert dial_request(dial, 'POST')[0] == 201
    assert cast.listener is not None
    assert b'<state>running</state>' in dial_request(dial, 'GET')[1]
    remote_connected = app.kodibrigde.remote_connected
    assert isinstance(remote_connected, Mock)
    remote_connected.assert_called_once_with(phone['name'])


@pytest.mark.parametrize('endpoint,bad_response', [
    ('generate_screen_id', reply('{"screenIdSecret":"fixture-private-body"}')),
    ('generate_screen_id', reply('<html>fixture-private-body</html>')),
    ('get_lounge_token_batch', reply('{"screens":[]}')),
    ('register_pairing_code', reply('fixture-private-body', 400)),
])
def test_invalid_setup_response_does_not_report_dial_running(receiver, endpoint, bad_response):
    cast, dial, traffic, outcomes = receiver
    outcomes[endpoint] = [bad_response]
    assert dial_request(dial, 'POST')[0] == 502
    assert cast.listener is None
    assert traffic[-1][1] == endpoint


def test_legacy_plain_screen_id_does_not_send_secret_fields(receiver):
    cast, _, traffic, outcomes = receiver
    outcomes['generate_screen_id'] = [reply('abcdefghijklmnopqrstuvwxyz\n')]
    assert cast.pair() == '123-456-789-012'
    assert traffic[1][3] == {'screen_ids': 'abcdefghijklmnopqrstuvwxyz'}
    for params in (traffic[2][2], traffic[3][3]):
        assert 'screenIdSecret' not in params
        assert 'enforce_screen_id_secret_validation' not in params


def test_replaced_listener_does_not_process_late_response(receiver, monkeypatch):
    cast, dial, traffic, outcomes = receiver
    assert dial_request(dial, 'POST')[0] == 201
    old_listener = cast.listener
    outcomes['bind'] = [reply(frame([4, ['remoteConnected', PHONE]])), bind('second-SID', 'second-session')]
    outcomes['generate_screen_id'] = [reply('{"screenId":"second-screen","screenIdSecret":"second-secret"}')]
    outcomes['get_lounge_token_batch'] = [reply('{"screens":[{"loungeToken":"second-token"}]}')]
    outcomes['register_pairing_code'] = [reply(status=204)]
    original = cast.session.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if method == 'GET' and urlsplit(url).path.endswith('/bind'):
            assert dial_request(dial, 'DELETE', '/apps/YouTube/run')[0] == 200
            assert dial_request(dial, 'POST')[0] == 201
        return response

    monkeypatch.setattr(cast.session, 'request', request)
    old_listener._listen()
    assert old_listener.stop and cast.listener is not old_listener
    assert not cast._profile_senders
    assert cast.player is None
    assert traffic[-2][2]['screenIdSecret'] == ['second-secret']
    assert not {'SID', 'gsessionid', 'AID'}.intersection(traffic[-2][2])


def test_send_failure_reports_status_without_logging_secrets(receiver, caplog):
    cast, dial, traffic, outcomes = receiver
    assert dial_request(dial, 'POST')[0] == 201
    outcomes['bind'] = [requests.Timeout(f'private request {SECRET}'), reply('private response', 403)]
    with caplog.at_level('DEBUG', logger=app.logger.name):
        cast.report_now_playing()
    assert len(traffic) == 6 and traffic[-2] == traffic[-1]
    assert 'Lounge send: HTTP 403' in caplog.text
    assert not any(private in caplog.text for private in (SECRET, TOKEN, 'private response', 'private request'))


def test_receive_400_rebinds_before_listening_again(receiver, monkeypatch, caplog):
    cast, dial, traffic, outcomes = receiver
    assert dial_request(dial, 'POST')[0] == 201
    outcomes['bind'] = [reply()]
    cast.handle_cmd((90, 'remoteConnected', PHONE))
    cast._profile_senders['stale-sender'] = PHONE
    cast.ofs = 12
    outcomes['get_lounge_token_batch'] = [
        reply('{"screens":[{"loungeToken":"fresh-token"}]}'),
        reply('{"screens":[{"loungeToken":"fresh-token"}]}'),
    ]
    denied = reply('fixture-private-body', 400)
    assert not denied
    outcomes['bind'] = [denied, reply('incomplete'), bind('fresh-SID', 'fresh-session'),
                        reply(frame([4, ['getNowPlaying']])), reply()]
    monkeypatch.setattr(app.monitor, 'waitForAbort', lambda delay: len([r for r in traffic if r[0] == 'GET' and r[1] == 'bind']) >= 2)
    # Stop on the first successful post-refresh response, not at a retry timer.
    original = cast.session.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if kwargs.get('data', {}).get('req0__sc') == 'nowPlaying':
            cast.listener.stop = True
        return response

    monkeypatch.setattr(cast.session, 'request', request)
    with caplog.at_level('DEBUG', logger=app.logger.name):
        cast.listener.run()
    channel = [(method, query, form) for method, endpoint, query, form in traffic if endpoint == 'bind']
    assert [method for method, _, _ in channel] == ['POST', 'POST', 'GET', 'POST', 'POST', 'GET', 'POST']
    for _, query, _ in channel[3:5]:
        assert not {'SID', 'gsessionid', 'AID'}.intersection(query)
    assert channel[5][1]['SID'] == ['fresh-SID'] and channel[5][1]['gsessionid'] == ['fresh-session']
    assert channel[5][1]['loungeIdToken'] == ['fresh-token'] and channel[5][1]['screenIdSecret'] == [SECRET]
    assert channel[6][2]['ofs'] == '0'
    assert not cast._profile_senders
    assert 'HTTP 400' in caplog.text and 'unknown' not in caplog.text
    assert SECRET not in caplog.text and 'fresh-token' not in caplog.text


@pytest.mark.parametrize('ambiguous', [False, True])
def test_rebind_lounge_status_routes_next_play_only_to_unambiguous_fresh_profile(receiver, monkeypatch, ambiguous):
    cast, dial, traffic, outcomes = receiver
    assert dial_request(dial, 'POST')[0] == 201
    listener = cast.listener
    old_playlist = {'listId': 'one', 'videoIds': 'video-one', 'currentIndex': '0'}
    new_playlist = {'listId': 'two', 'videoIds': 'video-two', 'currentIndex': '0'}
    outcomes['bind'] = [reply(frame([4, ['remoteConnected', PHONE]], [5, ['setPlaylist', old_playlist]])), reply()]
    listener._listen()

    phone = {'type': 'REMOTE_CONTROL', 'id': 'fresh-phone', 'name': 'Fresh Phone'}
    devices = [{'type': 'LOUNGE_SCREEN', 'id': 'receiver', 'name': 'Screen'}, phone]
    if ambiguous:
        devices.append({**phone, 'id': 'second-phone'})
    rebound = bind('fresh-SID', 'fresh-session').text + frame([2, ['loungeStatus', {'devices': json.dumps(devices)}]])
    outcomes['get_lounge_token_batch'] = [reply('{"screens":[{"loungeToken":"fresh-token"}]}')]
    outcomes['bind'] = [reply(status=400), reply(rebound), reply(frame([4, ['setPlaylist', new_playlist]]))]
    original = cast.session.request

    def request(method, url, **kwargs):
        if kwargs.get('data', {}).get('req0__sc') == 'onAutoplayModeChanged':
            outcomes['bind'].insert(0, reply())
        response = original(method, url, **kwargs)
        if method == 'GET' and kwargs.get('params', {}).get('SID') == 'fresh-SID':
            # Stop after the next receive's commands, not before processing its body.
            monkeypatch.setattr(app.monitor, 'abortRequested', lambda: True)
        return response

    monkeypatch.setattr(cast.session, 'request', request)
    monkeypatch.setattr(app.monitor, 'waitForAbort', lambda _: not outcomes['bind'])
    listener.run()

    assert cast.listener is listener
    assert b'<state>running</state>' in dial_request(dial, 'GET')[1]
    assert any(query.get('SID') == ['fresh-SID'] for method, _, query, _ in traffic if method == 'GET')
    assert cast.state.video_id == 'video-two'
    urls = [parse_qs(urlsplit(call.args[0]).query) for call in cast.player.play_from_youtube.call_args_list]
    expected = [('video-one', PHONE['id'])]
    if not ambiguous:
        expected.append(('video-two', phone['id']))
    assert [(q['video_id'][0], q['cast_device'][0]) for q in urls] == [
        (video, sha256(sender.encode()).hexdigest()) for video, sender in expected
    ]
    assert set(cast._profile_senders) == ({'fresh-phone', 'second-phone'} if ambiguous else {'fresh-phone'})
