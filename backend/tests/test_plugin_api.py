import base64
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from hermes_sdk import Plugin
import pytest

ROOT = Path(__file__).resolve().parents[2]
PREFIX = '/api/plugins/hermes-attention'
AUDIO = b'ID3synthetic fixture'


class BoundServices:
    def __init__(self, home, synthesize=None):
        self.profile_home = home
        self.media = types.SimpleNamespace(synthesize=synthesize or self.forbidden)

    @staticmethod
    def forbidden(text):
        raise AssertionError('Real TTS must never run')


class DashboardServices:
    def __init__(self, bound=None):
        self.bound = bound
        self.access_threads = []

    @property
    def services(self):
        self.access_threads.append(threading.current_thread())
        if self.bound is None:
            raise RuntimeError('No active profile')
        return self.bound


@pytest.fixture
def api(monkeypatch, tmp_path):
    source = ROOT / 'dashboard/plugin_api.py'
    spec = importlib.util.spec_from_file_location('attention_test_api', source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    edge = types.ModuleType('edge_tts')
    edge.Communicate = BoundServices.forbidden
    monkeypatch.setitem(sys.modules, 'edge_tts', edge)
    yield module, tmp_path
    module._worker.shutdown()


def client(api, services=None):
    app = FastAPI()
    dashboard = services or DashboardServices(BoundServices(api[1]))
    app.include_router(api[0].dashboard_backend.build_router(dashboard), prefix=PREFIX)
    return TestClient(app), dashboard


def output(home, data=AUDIO, *, legacy=False, suffix='.mp3'):
    directory = home / ('audio_cache' if legacy else 'cache/audio')
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / ('tts_fixture' + suffix)
    path.write_bytes(data)
    return str(path)


def post(test_client, body=None):
    return test_client.post(PREFIX + '/synthesize', json=body if body is not None else {'text': 'Attention'})


def test_auto_uses_bound_sdk_once_and_cleans(api):
    _, home = api
    calls = []
    def synth(text):
        calls.append((text, threading.current_thread()))
        return types.SimpleNamespace(paths=(output(home),))
    service = DashboardServices(BoundServices(home, synth))
    c, _ = client(api, service)
    response = post(c)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data == {'url': 'data:audio/mpeg;base64,' + base64.b64encode(AUDIO).decode(),
                    'mime': 'audio/mpeg', 'bytes': len(AUDIO), 'language': 'auto',
                    'voice': None, 'engine': 'hermes-configured'}
    assert response.headers['cache-control'] == 'no-store'
    assert [text for text, _ in calls] == ['Attention']
    assert calls[0][1] is not service.access_threads[0]
    assert len(service.access_threads) == 1
    assert not (home / 'cache/audio/tts_fixture.mp3').exists()
    assert not (home / 'cache/hermes-attention').exists()


def test_routes_bind_each_request_profile(api):
    homes = [api[1] / 'one', api[1] / 'two']
    service = DashboardServices()
    c, _ = client(api, service)
    seen = []
    for home in homes:
        def synth(text, home=home):
            seen.append(home)
            return types.SimpleNamespace(paths=(output(home),))
        service.bound = BoundServices(home, synth)
        assert post(c).status_code == 200
    assert seen == homes
    assert all(not (home / 'cache/audio/tts_fixture.mp3').exists() for home in homes)


def test_unbound_post_is_rejected_without_worker(api):
    c, service = client(api, DashboardServices())
    assert c.get(PREFIX + '/capabilities').status_code == 200
    assert post(c).status_code == 503
    assert len(service.access_threads) == 1
    assert not api[0]._guard.locked()


@pytest.mark.parametrize('body', [{}, {'text': ''}, {'text': ' '}, {'text': 'x' * 501},
                                      {'text': 3}, {'text': None},
                                      {'text': 'ok', 'output_path': '../escape.mp3'}])
def test_rejects_invalid_input_before_binding(api, body):
    c, service = client(api, DashboardServices())
    assert c.post(PREFIX + '/synthesize', json=body).status_code == 422
    assert service.access_threads == []


@pytest.mark.parametrize('text', ['x', 'x' * 500])
def test_accepts_boundary_text_lengths(api, text):
    service = DashboardServices(BoundServices(api[1], lambda received:
        types.SimpleNamespace(paths=(output(api[1], received.encode()),))))
    c, _ = client(api, service)
    assert post(c, {'text': text, 'language': 'auto'}).status_code == 200


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('suffix,mime', [('.mp3', 'audio/mpeg'), ('.wav', 'audio/wav'),
                                         ('.ogg', 'audio/ogg'), ('.flac', 'audio/flac'),
                                         ('.m4a', 'audio/mp4')])
def test_output_directories_and_types(api, legacy, suffix, mime):
    home = api[1]
    service = DashboardServices(BoundServices(home, lambda text:
        types.SimpleNamespace(paths=(output(home, legacy=legacy, suffix=suffix),))))
    c, _ = client(api, service)
    response = post(c)
    assert response.status_code == 200
    assert response.json()['mime'] == mime
    assert not (home / ('audio_cache' if legacy else 'cache/audio') / ('tts_fixture' + suffix)).exists()


@pytest.mark.parametrize('mode', ['throw', 'empty', 'missing', 'outside', 'symlink', 'directory',
                                  'unsupported', 'preexisting', 'many', 'many_outside'])
def test_unsafe_results_are_sanitized_and_preserve_unrelated_files(api, mode, caplog):
    home = api[1]
    outside = home / 'private.mp3'
    outside.write_bytes(b'PRIVATE')
    preexisting = home / 'cache/audio/old.mp3'
    preexisting.parent.mkdir(parents=True)
    preexisting.write_bytes(b'OLD')
    if mode == 'symlink':
        try:
            (home / 'cache/audio/link.mp3').symlink_to(outside)
        except OSError:
            pytest.skip('Creating symbolic links is not permitted')
        (home / 'cache/audio/link.mp3').unlink()
    generated = []
    def synth(text):
        if mode == 'throw':
            raise RuntimeError('SECRET private phrase')
        if mode == 'missing':
            return types.SimpleNamespace(paths=(str(home / 'cache/audio/missing.mp3'),))
        if mode == 'outside':
            return types.SimpleNamespace(paths=(str(outside),))
        if mode == 'preexisting':
            return types.SimpleNamespace(paths=(str(preexisting),))
        if mode == 'directory':
            path = home / 'cache/audio/dir.mp3'
            path.mkdir()
        elif mode == 'symlink':
            path = home / 'cache/audio/link.mp3'
            path.symlink_to(outside)
        else:
            path = Path(output(home, b'' if mode == 'empty' else AUDIO,
                               suffix='.html' if mode == 'unsupported' else '.mp3'))
            generated.append(path)
        paths = [str(path)]
        if mode in ('many', 'many_outside'):
            second = Path(output(home, AUDIO, suffix='.wav'))
            generated.append(second)
            paths.append(str(outside if mode == 'many_outside' else second))
        return types.SimpleNamespace(paths=tuple(paths))
    c, _ = client(api, DashboardServices(BoundServices(home, synth)))
    response = post(c, {'text': 'private phrase'})
    assert response.status_code == 502
    assert 'SECRET' not in response.text + caplog.text
    assert 'private phrase' not in response.text + caplog.text
    assert outside.read_bytes() == b'PRIVATE'
    assert preexisting.read_bytes() == b'OLD'
    assert all(not p.exists() for p in generated if mode != 'many_outside' or p.suffix != '.wav')
    if mode == 'many_outside':
        assert generated[-1].read_bytes() == AUDIO  # Unreturned file is untouched.
    if mode == 'symlink':
        assert (home / 'cache/audio/link.mp3').is_symlink()


@pytest.mark.parametrize('size,status', [(16 * 1024 * 1024, 200), (16 * 1024 * 1024 + 1, 413)])
def test_audio_size_limit(api, size, status):
    home = api[1]
    def synth(text):
        path = Path(output(home, b''))
        with path.open('wb') as stream:
            stream.truncate(size)
        return types.SimpleNamespace(paths=(str(path),))
    c, _ = client(api, DashboardServices(BoundServices(home, synth)))
    assert post(c).status_code == status
    assert not (home / 'cache/audio/tts_fixture.mp3').exists()


def test_overlapping_requests_are_rejected(api):
    started, release = threading.Event(), threading.Event()
    calls = []
    def synth(text):
        calls.append(text)
        started.set()
        assert release.wait(5)
        return types.SimpleNamespace(paths=(output(api[1]),))
    c, _ = client(api, DashboardServices(BoundServices(api[1], synth)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(post, c)
        assert started.wait(5)
        try:
            assert pool.submit(post, c).result(timeout=3).status_code == 429
            assert calls == ['Attention']
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 200
    assert post(c).status_code == 200


@pytest.mark.parametrize('language', ['auto', 'pl-PL'])
def test_late_timeout_cleanup_and_guard(api, monkeypatch, language):
    module, home = api
    started, release = threading.Event(), threading.Event()
    paths = []
    def synth(text, path=None, voice=None):
        path = Path(path or output(home))
        path.write_bytes(AUDIO)
        paths.append(path)
        started.set()
        assert release.wait(5)
        return types.SimpleNamespace(paths=(str(path),))
    monkeypatch.setattr(module, '_synthesize_edge', synth)
    c, _ = client(api, DashboardServices(BoundServices(home, synth)))
    monkeypatch.setattr(module, 'SYNTHESIS_TIMEOUT_SECONDS', 0.02)
    try:
        assert post(c, {'text': 'test', 'language': language}).status_code == 504
        assert started.wait(1) and paths[0].is_file()
        assert post(c).status_code == 429
    finally:
        release.set()
    deadline = time.monotonic() + 2
    while module._guard.locked() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not module._guard.locked()
    assert not paths[0].exists()
    monkeypatch.setattr(module, 'SYNTHESIS_TIMEOUT_SECONDS', 90)
    assert post(c).status_code == 200


def test_provider_error_and_timeout_are_sanitized(api):
    for error, status in [(RuntimeError('SECRET'), 502), (TimeoutError('SECRET'), 504),
                          (HTTPException(400, 'SECRET'), 502)]:
        def fail(text):
            raise error
        c, _ = client(api, DashboardServices(BoundServices(api[1], fail)))
        response = post(c)
        assert response.status_code == status
        assert 'SECRET' not in response.text
        assert not api[0]._guard.locked()


EXPECTED_VOICES = {
    'pl-PL': 'pl-PL-ZofiaNeural', 'en-US': 'en-US-AriaNeural',
    'en-GB': 'en-GB-SoniaNeural', 'de-DE': 'de-DE-KatjaNeural',
    'fr-FR': 'fr-FR-DeniseNeural', 'es-ES': 'es-ES-ElviraNeural',
    'it-IT': 'it-IT-ElsaNeural', 'pt-BR': 'pt-BR-FranciscaNeural',
    'uk-UA': 'uk-UA-PolinaNeural', 'ja-JP': 'ja-JP-NanamiNeural',
}


@pytest.mark.parametrize('language,voice', EXPECTED_VOICES.items())
def test_explicit_route_uses_fixed_edge_voice_without_changing_text(api, monkeypatch, language, voice):
    calls, paths = [], []
    text = 'Untranslated generic phrase.'
    class Communication:
        def __init__(self, actual_text, actual_voice):
            calls.append((actual_text, actual_voice))
        async def save(self, output_path):
            paths.append(Path(output_path))
            Path(output_path).write_bytes(b'ID3edge fixture')
    monkeypatch.setattr(sys.modules['edge_tts'], 'Communicate', Communication)
    response = client(api)[0].post('/api/plugins/hermes-attention/synthesize',
                                json={'text': text, 'language': language})
    assert response.status_code == 200, response.text
    data = response.json()
    assert calls == [(text, voice)]
    assert {k: data[k] for k in ('language', 'voice', 'engine')} == {
        'language': language, 'voice': voice, 'engine': 'edge'}
    assert data['bytes'] == len(b'ID3edge fixture')
    assert base64.b64decode(data['url'].split(',', 1)[1]) == b'ID3edge fixture'
    assert response.headers['cache-control'] == 'no-store'
    assert paths and all(not p.parent.exists() for p in paths)


@pytest.mark.parametrize('language', [None, '', 'pl', 'pl-pl', 'PL-PL', 'en', 'ru-RU',
                                     'zh-CN', '../pl-PL', 'en-US-AriaNeural', 1, True, ['pl-PL']])
def test_language_selection_is_a_strict_whitelist(api, language):
    response = client(api)[0].post('/api/plugins/hermes-attention/synthesize',
                               json={'text': 'ok', 'language': language})
    assert response.status_code == 422
    assert not (api[1] / 'cache').exists()


def test_capabilities_are_static_and_describe_selection_without_synthesis(api):
    response = client(api)[0].get('/api/plugins/hermes-attention/capabilities')
    assert response.status_code == 200, response.text
    assert response.json() == {
        'languages': ['auto', *EXPECTED_VOICES],
        'language_selection': 'edge',
        'version': '1.1.0',
        'default_language': 'auto',
        'supported_languages': ['auto', *EXPECTED_VOICES],
        'voices': EXPECTED_VOICES,
        'auto': {'engine': 'hermes-configured', 'voice': None, 'provider_overrides': False},
        'explicit': {'engine': 'edge', 'voice_selection': 'fixed-per-locale'},
        'translates_text': False,
    }
    assert not (api[1] / 'cache').exists()


def test_default_synthesis_deadline_is_ninety_seconds(api):
    assert getattr(api[0], 'SYNTHESIS_TIMEOUT_SECONDS', None) == 90


def test_edge_deadline_cancels_async_synthesis(api, monkeypatch):
    import asyncio
    cancelled = []
    class Communication:
        def __init__(self, text, voice):
            pass
        async def save(self, output_path):
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
    monkeypatch.setattr(sys.modules['edge_tts'], 'Communicate', Communication)
    monkeypatch.setattr(api[0], 'SYNTHESIS_TIMEOUT_SECONDS', 0.01)
    with pytest.raises(TimeoutError):
        api[0]._synthesize_edge('ok', str(api[1] / 'unused.mp3'), EXPECTED_VOICES['pl-PL'])
    assert cancelled == [True]


def test_provider_timeout_is_sanitized_as_gateway_timeout(api, monkeypatch):
    paths = []
    class Communication:
        def __init__(self, text, voice):
            pass
        async def save(self, output_path):
            path = Path(output_path)
            paths.append(path)
            path.write_bytes(b'ID3partial')
            raise TimeoutError('SECRET private path')
    monkeypatch.setattr(sys.modules['edge_tts'], 'Communicate', Communication)
    response = client(api)[0].post('/api/plugins/hermes-attention/synthesize',
                               json={'text': 'ok', 'language': 'en-US'})
    assert response.status_code == 504, response.text
    assert 'SECRET' not in response.text
    assert paths and all(not p.parent.exists() for p in paths)
    assert not api[0]._guard.locked()


def test_real_sdk_plugin_registration():
    import yaml
    assert (ROOT / 'plugin.yaml').is_file(), 'Missing plugin manifest'
    manifest = yaml.safe_load((ROOT / 'plugin.yaml').read_text())
    assert manifest['name'] == 'hermes-attention'
    assert manifest['version'] == json.loads((ROOT / 'package.json').read_text())['version']
    assert manifest['requires_hermes'] == '>=1.1.0'
    assert (ROOT / 'desktop/plugin.js').is_file()
    assert manifest['provides_tools'] == []
    assert manifest['provides_hooks'] == []
    dashboard = json.loads((ROOT / 'dashboard/manifest.json').read_text())
    assert dashboard['name'] == manifest['name']
    assert dashboard['version'] == '1.1.0'
    assert dashboard['api'] == 'plugin_api.py'
    assert dashboard['tab']['hidden'] is True
    spec = importlib.util.spec_from_file_location('attention_registration', ROOT / '__init__.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert isinstance(module.plugin, Plugin)
    assert module.plugin.tools == ()
    assert module.plugin.subscriptions == ()

@pytest.mark.parametrize('language', ['auto', 'pl-PL'])
def test_cache_link_outside_profile_is_rejected_before_synthesis(api, language, monkeypatch):
    home = api[1] / 'profile'
    home.mkdir()
    other = api[1] / 'other'
    other.mkdir()
    try:
        (home / 'cache').symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip('Creating symbolic links is not permitted')
    calls = []
    monkeypatch.setattr(api[0], '_synthesize_edge', lambda *args: calls.append(args))
    c, _ = client(api, DashboardServices(BoundServices(home, calls.append)))
    assert post(c, {'text': 'test', 'language': language}).status_code == 502
    assert calls == []
    assert not list(other.iterdir())


def test_invalid_sdk_paths_do_not_lock_worker(api):
    c, _ = client(api, DashboardServices(BoundServices(api[1], lambda text: types.SimpleNamespace(paths=None))))
    assert post(c).status_code == 502
    assert not api[0]._guard.locked()


def test_no_posix_open_flags_required(api, monkeypatch):
    for flag in ('O_DIRECTORY', 'O_NOFOLLOW', 'O_NONBLOCK'):
        monkeypatch.delattr(os, flag, raising=False)
    c, _ = client(api, DashboardServices(BoundServices(api[1], lambda text:
        types.SimpleNamespace(paths=(output(api[1]),)))))
    assert post(c).status_code == 200
