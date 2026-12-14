import io
import json
import sys
from types import SimpleNamespace

import pytest

import quality_probe
import youtube_download as youtube


COOKIES = '# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tprivate-test-value\n'


@pytest.fixture(autouse=True)
def clean_youtube_config(monkeypatch):
    for key in ('YOUTUBE_COOKIES', 'YOUTUBE_COOKIES_FILE', 'YOUTUBE_COOKIES_BROWSER', 'YOUTUBE_COOKIES_PROFILE'):
        monkeypatch.delenv(key, raising=False)


def test_browser_is_opt_in_and_anonymous_is_not_probed_twice(tmp_path):
    assert youtube.youtube_auth_attempts(tmp_path) == [
        ('anonymous-fallback', {'cookiefile': None, 'cookiesfrombrowser': None}),
    ]


def test_explicit_browser_profile_and_file_are_separate_sessions(monkeypatch, tmp_path):
    monkeypatch.setenv('YOUTUBE_COOKIES_BROWSER', 'Brave')
    monkeypatch.setenv('YOUTUBE_COOKIES_PROFILE', 'Profile 2')
    monkeypatch.setenv('YOUTUBE_COOKIES_FILE', 'fresh.txt')
    (tmp_path / 'www.youtube.com_cookies.txt').write_text(COOKIES)

    attempts = youtube.youtube_auth_attempts(tmp_path)

    assert [name for name, _ in attempts] == ['browser-auth', 'cookie-auth', 'anonymous-fallback']
    assert attempts[0][1] == {'cookiesfrombrowser': ('brave', 'Profile 2'), 'cookiefile': None}
    assert attempts[1][1] == {'cookiesfrombrowser': None, 'cookiefile': tmp_path / 'fresh.txt'}
    assert attempts[-1][1] == {'cookiesfrombrowser': None, 'cookiefile': None}


@pytest.mark.parametrize('source_kind', ['file', 'environment'])
def test_cookie_sessions_never_modify_source_or_reuse_mutated_snapshot(monkeypatch, tmp_path, source_kind):
    path = tmp_path / 'www.youtube.com_cookies.txt'
    path.write_text(COOKIES, encoding='utf-8')
    if source_kind == 'environment':
        monkeypatch.setenv('YOUTUBE_COOKIES', COOKIES.replace('private-test-value', 'env-private'))
    options = youtube.youtube_auth_attempts(tmp_path)[0][1]
    snapshots = []
    seen = []

    class FakeYDL:
        def __init__(self, opts):
            self.cookiefile = opts['cookiefile']
            snapshots.append(self.cookiefile)
            seen.append(self.cookiefile.read())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            # Real yt-dlp writes response cookies on exit, even after a failure.
            self.cookiefile.seek(0)
            self.cookiefile.truncate()
            self.cookiefile.write('mutated session')

    with youtube.open_youtube_dl(options, FakeYDL):
        pass
    with pytest.raises(RuntimeError, match='download failed'):
        with youtube.open_youtube_dl(options, FakeYDL):
            raise RuntimeError('download failed')

    assert seen[0] == seen[1] == (COOKIES if source_kind == 'file' else COOKIES.replace('private-test-value', 'env-private'))
    assert snapshots[0] is not snapshots[1]
    assert all(snapshot.closed for snapshot in snapshots)
    assert path.read_text(encoding='utf-8') == COOKIES


@pytest.mark.parametrize('content', [
    'private-test-value',
    COOKIES.replace('\t0\t', '\tinvalid-private-test-value\t'),
    COOKIES.replace('\tTRUE\t/', '\tFALSE\t/'),
    COOKIES.replace('\t0\t', '\t' + ('9' * 400) + '\t'),
    '# Netscape HTTP Cookie File\nprivate-test-value',
])
def test_malformed_cookie_contents_never_reach_downloader_or_logs(content, capsys):
    with pytest.raises(youtube.YouTubeDownloadError) as error:
        with youtube.open_youtube_dl({'cookiefile': io.StringIO(content)}, lambda _: pytest.fail('must validate first')):
            pass
    assert 'Netscape' in str(error.value)
    assert 'private-test-value' not in str(error.value)
    assert 'private-test-value' not in str(capsys.readouterr())


def test_bom_and_httponly_cookies_are_accepted():
    content = '\ufeff' + COOKIES.replace('.youtube.com', '#HttpOnly_.youtube.com')
    assert youtube._validated_cookie_text(io.StringIO(content)) == content.lstrip('\ufeff')


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('expires', ['0', '2000000000.0'])
def test_real_ytdlp_loads_and_saves_snapshot_without_changing_export(tmp_path, newline, expires):
    yt_dlp = pytest.importorskip('yt_dlp')
    path = tmp_path / 'cookies.txt'
    content = COOKIES.replace('\t0\t', f'\t{expires}\t').replace('\n', newline)
    path.write_bytes(content.encode('utf-8'))
    for source in (path, io.StringIO(content), path):
        with youtube.open_youtube_dl({'cookiefile': source, 'quiet': True}, yt_dlp.YoutubeDL) as ydl:
            assert any(cookie.name == 'SID' and cookie.value == 'private-test-value' for cookie in ydl.cookiejar)
            ydl.cookiejar.clear()
    assert path.read_bytes() == content.encode('utf-8')


def test_missing_configured_cookie_file_has_actionable_error(tmp_path):
    with pytest.raises(youtube.YouTubeDownloadError, match='YOUTUBE_COOKIES_FILE'):
        youtube._validated_cookie_text(tmp_path / 'missing.txt')


def test_node_is_enabled_for_youtube_challenges(monkeypatch):
    monkeypatch.setattr(youtube.shutil, 'which', lambda name: '/bin/node' if name == 'node' else None)
    options = youtube.youtube_base_options()
    assert options['js_runtimes'] == {'node': {'path': '/bin/node'}}
    assert options['noplaylist'] is True
    assert 'extractor_args' not in options


@pytest.mark.parametrize('configured,expected_gb', [
    (None, 2), ('8', 8), ('0.5', 0.5), ('0', 2), ('-1', 2), ('lots', 2), ('inf', 2), ('nan', 2),
])
def test_download_limit_is_configurable_with_a_safe_default(monkeypatch, configured, expected_gb):
    # A fixed 2 GB cap broke long 4K sources with no way to raise it.
    if configured is None:
        monkeypatch.delenv('OPENSHORTS_MAX_DOWNLOAD_GB', raising=False)
    else:
        monkeypatch.setenv('OPENSHORTS_MAX_DOWNLOAD_GB', configured)
    assert youtube.max_download_bytes() == int(expected_gb * 1024 ** 3)
    assert youtube.youtube_base_options()['max_filesize'] == int(expected_gb * 1024 ** 3)


@pytest.mark.parametrize('video_size,ceiling,excluded,expected', [
    (101, 1080, (), '248+140'),  # Prefer a fitting 1080p WebM over 720p MP4.
    (100, 1080, (), '399+140'),  # A 100-byte video and 20-byte audio both fit.
    (None, 1080, (), '399+140'),  # An estimate alone cannot establish oversize.
    (100, 720, (), '398+140'),
    (100, 1080, ('140',), '399+139'),
    (100, 1080, ('248', '399'), '398+140'),
    (100, 1080, ('140', '139'), '18'),  # Only the combined file fits.
])
def test_real_ytdlp_selects_complete_format_under_each_file_limit(video_size, ceiling, excluded, expected):
    yt_dlp = pytest.importorskip('yt_dlp')
    formats = [
        dict(format_id='399', ext='mp4', vcodec='av01', acodec='none', height=1080,
             filesize=video_size, filesize_approx=120),
        dict(format_id='248', ext='webm', vcodec='vp9', acodec='none', height=1080, filesize=98),
        dict(format_id='398', ext='mp4', vcodec='av01', acodec='none', height=720, filesize=100),
        dict(format_id='140', ext='m4a', vcodec='none', acodec='mp4a', filesize=20, abr=128),
        dict(format_id='139', ext='m4a', vcodec='none', acodec='mp4a', filesize=10, abr=48),
        dict(format_id='141', ext='m4a', vcodec='none', acodec='mp4a', filesize=101, abr=256),
        dict(format_id='18', ext='mp4', vcodec='avc1', acodec='mp4a', height=360, filesize=60),
        dict(format_id='22', ext='mp4', vcodec='avc1', acodec='mp4a', height=720, filesize=120),
    ]
    for fmt in formats:
        fmt['url'] = 'https://example.invalid/stream'
    options = {'format': youtube.youtube_format_spec(100, ceiling, excluded), 'quiet': True, 'cachedir': False}
    with yt_dlp.YoutubeDL(options, auto_init=False) as ydl:
        selected = ydl.process_ie_result({
            'id': 'test', 'title': 'Test', 'extractor': 'youtube', 'extractor_key': 'Youtube',
            'formats': formats,
        }, download=False)
    assert selected['format_id'] == expected


def test_finished_only_transfer_checks_real_size_before_accepting(tmp_path):
    transfer = youtube.YouTubeTransfer(tmp_path, 100)
    track = {"format_id": "18"}
    transfer.track_selection(track, incomplete=False)
    with pytest.raises(youtube.DownloadSizeExceeded):
        transfer.check_progress({"status": "finished", "info_dict": track, "total_bytes": 101})
    assert transfer.pending == {"18"}
    transfer.check_progress({"status": "finished", "info_dict": track, "downloaded_bytes": 100})
    assert not transfer.pending


def test_real_ytdlp_keeps_combined_format_partials_separate(tmp_path):
    yt_dlp = pytest.importorskip('yt_dlp')
    paths = []
    for fid in ('22', '18'):
        transfer = youtube.YouTubeTransfer(tmp_path, 100)
        options = {
            'outtmpl': 'source.%(ext)s', 'paths': transfer.paths, 'match_filter': transfer.track_selection,
            'format': youtube.youtube_format_spec(100), 'quiet': True, 'cachedir': False,
        }
        with yt_dlp.YoutubeDL(options, auto_init=False) as ydl:
            def skip_download(filename, info, **kwargs):
                paths.append(filename)
                return False, False

            ydl.dl = skip_download
            ydl.process_ie_result({
                'id': 'test', 'title': 'Test', 'extractor': 'youtube', 'extractor_key': 'Youtube',
                'formats': [dict(format_id=fid, url='https://example.invalid/stream', ext='mp4',
                                 vcodec='avc1', acodec='mp4a', height=360)],
            }, download=True)
        assert transfer.pending == {fid}
    assert len(set(paths)) == 2


@pytest.mark.parametrize('message,expected', [
    ("Sign in to confirm you’re not a bot", 'YouTube requires sign-in'),
    ('Could not copy Chrome cookie database', 'Fully close'),
    ('Failed to decrypt with DPAPI', 'Netscape'),
    ('Video unavailable', 'Video unavailable'),
    ('No space left on device', 'No space left on device'),
])
def test_failure_advice_matches_the_actual_cause(message, expected):
    result = youtube.youtube_failure_message([RuntimeError(message)])
    assert expected in result
    assert 'IP ban' not in result


@pytest.mark.parametrize('browser_error,expected', [
    ('ERROR: Could not copy Chrome cookie database. See ...', 'Fully close'),
    ('ERROR: Failed to decrypt with DPAPI', 'Netscape'),
])
def test_browser_cause_survives_a_later_bot_check(browser_error, expected):
    result = youtube.youtube_failure_message([
        RuntimeError(browser_error),
        RuntimeError("ERROR: [youtube] abc: Sign in to confirm you’re not a bot."),
    ])
    assert result.index(expected) < result.index('YouTube requires sign-in')


def test_browser_advice_keeps_the_other_attempts_error():
    result = youtube.youtube_failure_message([
        RuntimeError('ERROR: Could not copy Chrome cookie database. See ...'),
        RuntimeError('ERROR: [youtube] abc: Video unavailable. This video is private'),
    ])
    assert 'Fully close' in result and 'This video is private' in result


def test_quality_probe_uses_env_cookies_and_same_js_runtime(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('YOUTUBE_COOKIES', COOKIES)
    monkeypatch.setenv('YOUTUBE_COOKIES_FILE', str(tmp_path / 'must-not-be-created.txt'))
    monkeypatch.setattr(sys, 'argv', ['quality_probe.py', '--url', 'https://www.youtube.com/watch?v=test'])
    monkeypatch.setattr(youtube.shutil, 'which', lambda name: '/bin/node' if name == 'node' else None)
    seen = []

    class FakeYDL:
        def __init__(self, options):
            seen.append(options)
            assert options['cookiefile'].read() == COOKIES
            assert options['js_runtimes'] == {'node': {'path': '/bin/node'}}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            assert download is False
            return {'formats': [{'vcodec': 'h264', 'height': 1080}]}

    monkeypatch.setitem(sys.modules, 'yt_dlp', SimpleNamespace(YoutubeDL=FakeYDL))
    assert quality_probe.main() == 0
    assert json.loads(capsys.readouterr().out)['max_height'] == 1080
    assert len(seen) == 1
    assert not (tmp_path / 'must-not-be-created.txt').exists()


def test_quality_probe_only_counts_video_that_fits_the_limit(monkeypatch, capsys):
    monkeypatch.setenv('OPENSHORTS_MAX_DOWNLOAD_GB', '2')
    monkeypatch.setattr(quality_probe, 'youtube_auth_attempts', lambda: [('anonymous-fallback', {})])
    monkeypatch.setattr(sys, 'argv', ['quality_probe.py', '--url', 'https://www.youtube.com/watch?v=test'])

    class FakeYDL:
        def __init__(self, options):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def extract_info(self, url, download):
            return {'formats': [
                {'vcodec': 'av1', 'height': 1080, 'filesize': 2 * 1024 ** 3 + 1},
                {'vcodec': 'av1', 'height': 480, 'filesize': 2 * 1024 ** 3},
                {'vcodec': 'none', 'acodec': 'aac', 'filesize': 100},
            ]}

    monkeypatch.setitem(sys.modules, 'yt_dlp', SimpleNamespace(YoutubeDL=FakeYDL))
    assert quality_probe.main() == 0
    assert json.loads(capsys.readouterr().out)['max_height'] == 480
