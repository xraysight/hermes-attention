"""Optional audio generation API; playback belongs to the desktop client."""
import asyncio
import base64
import os
import stat
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

_guard = Lock()  # Fail fast rather than queue paid requests; held through file cleanup.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix='attention-tts')
SYNTHESIS_TIMEOUT_SECONDS = 90
MAX_AUDIO_BYTES = 16 * 1024 * 1024
EDGE_VOICES = {
    'pl-PL': 'pl-PL-ZofiaNeural', 'en-US': 'en-US-AriaNeural',
    'en-GB': 'en-GB-SoniaNeural', 'de-DE': 'de-DE-KatjaNeural',
    'fr-FR': 'fr-FR-DeniseNeural', 'es-ES': 'es-ES-ElviraNeural',
    'it-IT': 'it-IT-ElsaNeural', 'pt-BR': 'pt-BR-FranciscaNeural',
    'uk-UA': 'uk-UA-PolinaNeural', 'ja-JP': 'ja-JP-NanamiNeural',
}
MIME_TYPES = {'.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg',
              '.flac': 'audio/flac', '.m4a': 'audio/mp4'}


class _AudioTooLarge(Exception):
    pass


class SynthesisRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: str = Field(strict=True, min_length=1, max_length=500)
    language: Literal['auto', 'pl-PL', 'en-US', 'en-GB', 'de-DE', 'fr-FR',
                      'es-ES', 'it-IT', 'pt-BR', 'uk-UA', 'ja-JP'] = 'auto'

    @field_validator('text')
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError('Text must not be blank')
        return value


class _DashboardBackend:
    def build_router(self, services):
        router = APIRouter()

        @router.get('/capabilities')
        def capabilities():
            return {
                'languages': ['auto', *EDGE_VOICES],
                'language_selection': 'edge',
                'version': '1.1.0',
                'default_language': 'auto',
                'supported_languages': ['auto', *EDGE_VOICES],
                'voices': dict(EDGE_VOICES),
                'auto': {'engine': 'hermes-configured', 'voice': None, 'provider_overrides': False},
                'explicit': {'engine': 'edge', 'voice_selection': 'fixed-per-locale'},
                'translates_text': False,
            }

        @router.post('/synthesize')
        def synthesize(body: SynthesisRequest):
            try:
                bound = services.services  # Capture on the authorized request thread.
            except Exception:
                raise HTTPException(503, 'Speech synthesis unavailable') from None
            if not _guard.acquire(blocking=False):
                raise HTTPException(429, 'Speech synthesis is busy')
            try:
                future = _worker.submit(_render, body, bound)
            except Exception:
                _guard.release()
                raise HTTPException(502, 'Speech synthesis failed') from None
            try:
                return future.result(timeout=SYNTHESIS_TIMEOUT_SECONDS)
            except FutureTimeout:
                # The worker owns cleanup and the guard until the provider exits.
                raise HTTPException(504, 'Speech synthesis timed out') from None

        return router


dashboard_backend = _DashboardBackend()


def _check_cache(home, directory):
    # The profile home itself may be linked, but cache links must not redirect to another profile.
    if directory.resolve() != home.resolve() / directory.relative_to(home):
        raise ValueError('Redirected audio cache')


def _regular_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('Expected a regular audio file without additional links')
    return info


def _read_audio(path, info):
    mime = MIME_TYPES[path.suffix.lower()]
    if info.st_size > MAX_AUDIO_BYTES:
        raise _AudioTooLarge
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError('Audio file changed')
        audio = stream.read(MAX_AUDIO_BYTES + 1)
    if len(audio) > MAX_AUDIO_BYTES:
        raise _AudioTooLarge
    if not audio:
        raise ValueError('Empty audio')
    return audio, mime


def _automatic(services, home, text):
    # Hermes chooses the output path in a shared cache, not a per-request directory.
    directories = (home / 'cache' / 'audio', home / 'audio_cache')
    existing = set()
    for directory in directories:
        _check_cache(home, directory)
        try:
            existing.update(directory.iterdir())
        except FileNotFoundError:
            pass

    paths = services.media.synthesize(text).paths
    if not isinstance(paths, tuple):
        raise ValueError('Invalid speech response')
    generated = []
    try:
        for raw in paths:
            if not isinstance(raw, str):
                continue
            path = Path(raw)
            if path.parent not in directories or path in existing:
                continue
            try:
                _check_cache(home, path.parent)
                generated.append((path, _regular_file(path)))
            except (OSError, ValueError):
                continue
        if len(paths) != 1 or len(generated) != 1:
            raise ValueError('Expected one new audio file')
        return _read_audio(*generated[0])
    finally:
        for path, info in generated:
            try:
                _check_cache(home, path.parent)
                if os.path.samestat(info, path.lstat()):
                    path.unlink()
            except (OSError, ValueError):
                pass


def _render(body, services):
    try:
        home = services.profile_home
        voice = EDGE_VOICES.get(body.language)
        if voice is None:
            audio, mime = _automatic(services, home, body.text)
        else:
            cache = home / 'cache' / 'hermes-attention'
            _check_cache(home, cache)
            cache.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix='tts-', dir=cache) as temporary:
                path = Path(temporary) / 'speech.mp3'
                _synthesize_edge(body.text, str(path), voice)
                audio, mime = _read_audio(path, _regular_file(path))
        return JSONResponse({'url': f'data:{mime};base64,' + base64.b64encode(audio).decode('ascii'),
                             'mime': mime, 'bytes': len(audio), 'language': body.language,
                             'voice': voice, 'engine': 'edge' if voice else 'hermes-configured'},
                            headers={'Cache-Control': 'no-store'})
    except _AudioTooLarge:
        raise HTTPException(413, 'Audio exceeds 16 MiB') from None
    except TimeoutError:
        raise HTTPException(504, 'Speech synthesis timed out') from None
    except Exception:
        raise HTTPException(502, 'Speech synthesis failed') from None
    finally:
        _guard.release()


def _synthesize_edge(text, output_path, voice):
    import edge_tts
    asyncio.run(asyncio.wait_for(edge_tts.Communicate(text, voice).save(output_path),
                                 timeout=SYNTHESIS_TIMEOUT_SECONDS))