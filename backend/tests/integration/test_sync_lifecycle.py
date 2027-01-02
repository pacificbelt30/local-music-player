"""Opt-in real API + Celery + Redis + SQLite + FFmpeg container lifecycle tests.

SYNC_DOCKER_TESTS=1 SYNC_APP_TEST_IMAGE=<freshly-built-image> pytest -s ...
The remote YouTube/media boundary is deterministic; no real YouTube calls occur.
Only test-owned containers, network and temporary bind directories are touched.
"""
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('SYNC_DOCKER_TESTS') != '1',reason='Opt-in Docker integration test')


def wait(check, timeout=35):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        try:
            result=check()
            if result:return result
        except (OSError,KeyError,subprocess.CalledProcessError):pass
        time.sleep(.15)
    raise AssertionError('container scenario did not complete before its deadline')


class Stack:
    def __init__(self,directory):
        self.root=directory; self.name='sync-test-'+uuid.uuid4().hex[:10]
        self.names=[]; self.image=os.environ['SYNC_APP_TEST_IMAGE']
        self.env={k:v for k,v in os.environ.items() if k not in ('DOCKER_HOST','DOCKER_CONTEXT','DOCKER_TLS','DOCKER_TLS_VERIFY','DOCKER_CERT_PATH')}
        for part in ('data','downloads','fixtures'):(directory/part).mkdir()
        self.docker('network','create',self.name)
    def docker(self,*args):
        return subprocess.check_output(['docker','--host=unix:///var/run/docker.sock',*args],env=self.env,text=True,stderr=subprocess.PIPE).strip()
    def run(self,node,*args):
        name=self.name+'-'+node
        if name not in self.names:self.names.append(name)
        return self.docker('run','-d','--name',name,'--network',self.name,'--network-alias',node,*args)
    def start(self):
        self.run('redis','redis:7-alpine')
        wait(lambda:self.docker('exec',self.name+'-redis','redis-cli','ping')=='PONG')
        self.start_app('api');self.start_app('worker')
    def start_app(self,node):
        args=[]
        for part in ('data','downloads','fixtures'):args+=['--mount',f'type=bind,src={self.root/part},dst=/{part}']
        args+=['--mount',f'type=bind,src={Path(__file__).with_name("sync_fixture_boot.py")},dst=/test-boot.py,readonly']
        for key,value in {'DATABASE_URL':'sqlite:////data/music.db','DATA_PATH':'/data','DOWNLOADS_PATH':'/downloads','REDIS_URL':'redis://redis:6379/0','REDIS_RESULT_BACKEND':'redis://redis:6379/1','SECRET_TOKEN':'','PYTHONPATH':'/app/backend','SYNC_LOCK_TIMEOUT_SECONDS':'6'}.items():args+=['-e',f'{key}={value}']
        if node=='api':args+=['-p',f'127.0.0.1:{getattr(self,"port","")}:8000']
        self.run(node,*args,self.image,'python','/test-boot.py',node)
        if node=='api':
            self.port=int(self.docker('port',self.name+'-api','8000/tcp').rsplit(':',1)[1]);wait(lambda:self.request('GET','/settings'))
        else:
            ping = f"from app.tasks.celery_app import celery_app; print(bool(celery_app.control.ping(destination=['fixture@{node}'],timeout=1)))"
            wait(lambda: self.docker('exec', self.name+'-api', 'python', '-c', ping) == 'True')
    def request(self,method,path,body=None):
        req=urllib.request.Request(f'http://127.0.0.1:{self.port}/api/v1{path}',method=method,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json'})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=10) as response:
            data=response.read();return json.loads(data) if data else None
    def remote(self,pid,ids):
        file=self.root/'fixtures'/f'{pid}.json';tmp=file.with_suffix('.tmp')
        tmp.write_text(json.dumps([{'youtube_id':vid,'title':vid,'position':i} for i,vid in enumerate(ids)]));tmp.replace(file)
    def hold(self,vid):p=self.root/'fixtures'/f'hold-{vid}';p.touch();return p
    def starts(self,vid):
        path=self.root/'fixtures'/'events.jsonl'
        return sum(json.loads(line)=={'id':vid,'event':'start'} for line in path.read_text().splitlines()) if path.exists() else 0
    def add(self,pid):return self.request('POST','/youtube/syncs',{'source_type':'url','source_url':f'https://www.youtube.com/playlist?list={pid}'})
    def tracks(self,sync):return self.request('GET',f'/youtube/syncs/{sync["id"]}/tracks')
    def send_track(self,track):
        code="from app.tasks.celery_app import celery_app; celery_app.send_task('app.tasks.sync_playlist.download_playlist_sync_track',args=["+str(track)+"],queue='downloads')"
        self.docker('exec',self.name+'-api','python','-c',code)
    def restart(self,node):
        self.docker('rm','-f',self.name+'-'+node);self.start_app(node)
    def clean(self):
        for name in self.names:
            result=subprocess.run(["docker","--host=unix:///var/run/docker.sock","logs","--tail","200",name],env=self.env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            (self.root/(name+".log")).write_text(result.stdout)
        for name in reversed(self.names):
            try:self.docker('rm','-f',name)
            except subprocess.CalledProcessError:pass
        self.docker('network','rm',self.name)
        # Test-owned bind mounts may have been written by the image's root user.
        self.docker('run','--rm','--mount',f'type=bind,src={self.root},dst=/test-data','--entrypoint','sh',self.image,'-c',f'chown -R {os.getuid()}:{os.getgid()} /test-data')


@pytest.fixture(scope='module')
def stack(tmp_path_factory):
    if not os.environ.get('SYNC_APP_TEST_IMAGE'):pytest.fail('Set SYNC_APP_TEST_IMAGE to a freshly built application image')
    stack=Stack(tmp_path_factory.mktemp('sync-stack'))
    try:
        stack.start()
        defaults = stack.request("GET", "/settings")
        assert defaults["youtube_download_interval_seconds"] == 10
        assert defaults["youtube_cooldown_minutes"] == 15
        stack.request("PATCH", "/settings", {"youtube_download_interval_seconds": 1})
        yield stack
    finally:stack.clean()


def test_simultaneous_manual_and_worker_tasks_download_once(stack):
    gate=stack.hold('duplicate');stack.remote('PLduplicate',['duplicate']);sync=stack.add('PLduplicate')
    wait(lambda:stack.starts('duplicate')==1)
    track=stack.tracks(sync)[0]
    for _ in range(2):
        stack.request('POST',f'/youtube/syncs/{sync["id"]}/run');stack.send_track(track['id'])
    # Redis proves that renewed leases remain held beyond one TTL.
    wait(lambda:stack.docker('exec',stack.name+'-redis','redis-cli','ttl',f'lmp:playlist-track:{track["id"]}') not in ('-1','-2'))
    time.sleep(7)
    assert stack.starts('duplicate')==1
    gate.unlink();wait(lambda:stack.tracks(sync)[0]['status']=='complete')
    assert len(list((stack.root/'downloads'/'PLduplicate').glob('*.mp3')))==1


def test_pause_leaves_queued_track_for_resume_and_manual_run_works(stack):
    stack.remote('PLpause',[]);sync=stack.add('PLpause')
    stack.request('PATCH',f'/youtube/syncs/{sync["id"]}',{'enabled':False})
    stack.remote('PLpause',['manual-paused'])
    stack.request('POST',f'/youtube/syncs/{sync["id"]}/run')
    wait(lambda:stack.tracks(sync) and stack.tracks(sync)[0]['status']=='complete')
    assert stack.starts('manual-paused')==1
    assert not next(s for s in stack.request('GET','/youtube/syncs') if s['id']==sync['id'])['enabled']
    code = "from app.database import SessionLocal; from app.models import PlaylistSyncTrack; from app.tasks.sync_playlist import enqueue_playlist_track; s=SessionLocal(); t=PlaylistSyncTrack(playlist_sync_id="+str(sync['id'])+",youtube_id='queued-paused',title='Queued',status='pending'); s.add(t); s.commit(); enqueue_playlist_track(s,t); print(t.celery_task_id)"
    task_id=stack.docker('exec',stack.name+'-api','python','-c',code).splitlines()[-1]
    wait(lambda:stack.docker('exec',stack.name+'-api','python','-c',"from app.tasks.celery_app import celery_app; print(celery_app.AsyncResult('"+task_id+"').ready())")=='True')
    assert stack.starts('queued-paused')==0
    stack.remote('PLpause',['manual-paused','queued-paused'])
    stack.request('PATCH',f'/youtube/syncs/{sync["id"]}',{'enabled':True})
    stack.request('POST',f'/youtube/syncs/{sync["id"]}/run')
    wait(lambda:len(stack.tracks(sync))==2 and all(t['status']=='complete' for t in stack.tracks(sync)))
    assert stack.starts('queued-paused')==1


def test_api_and_worker_recreation_preserve_settings_and_recover_interrupted_download(stack):
    gate=stack.hold('restart');stack.remote('PLrestart',['restart']);sync=stack.add('PLrestart')
    wait(lambda:stack.starts('restart')==1);track=stack.tracks(sync)[0]
    stack.request('PATCH','/settings',{'default_audio_quality':'320'})
    stack.restart('worker');stack.restart('api')
    assert stack.request('GET','/settings')['default_audio_quality']=='320'
    # Dead worker locks expire without deleting unrelated Redis keys.
    wait(lambda:stack.docker('exec',stack.name+'-redis','redis-cli','exists',f'lmp:playlist-track:{track["id"]}')=='0')
    gate.unlink();stack.request('POST',f'/youtube/syncs/{sync["id"]}/run')
    wait(lambda:stack.tracks(sync)[0]['status']=='complete')
    assert stack.starts('restart')==2
    assert len(list((stack.root/'downloads'/'PLrestart').glob('*.mp3')))==1


def test_delete_during_download_does_not_resurrect_files_or_rows(stack):
    gate=stack.hold('delete');stack.remote('PLdelete',['delete']);sync=stack.add('PLdelete')
    wait(lambda:stack.starts('delete')==1)
    stack.request('DELETE',f'/youtube/syncs/{sync["id"]}?delete_files=true');gate.unlink()
    directory=stack.root/'downloads'/'PLdelete'
    wait(lambda:not list(directory.glob('.lmp-*')))
    assert not list(directory.glob('*.mp3'))
    assert not any(s['id']==sync['id'] for s in stack.request('GET','/youtube/syncs'))


def test_batch_profile_history_and_retained_restore_through_real_api(stack):
    stack.remote('PLexperience',['profile-first','profile-second'])
    profile=stack.request('POST','/workspace/profiles',{'name':'My phone','audio_format':'m4a','audio_quality':'192'})
    plan=stack.request('POST','/workspace/intake/preview',{'text':'https://www.youtube.com/playlist?list=PLexperience','profile_id':profile['id']})
    result=stack.request('POST','/workspace/intake/commit',{'token':plan['token'],'indices':[0]})
    sync={'id':result['results']['0']['id']}
    wait(lambda:len(stack.tracks(sync))==2 and all(t['status']=='complete' for t in stack.tracks(sync)))
    directory=stack.root/'downloads'/'PLexperience'
    assert len(list(directory.glob('*.m4a')))==2
    stack.remote('PLexperience',['profile-first']);stack.request('POST',f'/youtube/syncs/{sync["id"]}/run')
    wait(lambda:len(stack.tracks(sync))==1)
    history=stack.request('GET',f'/workspace/syncs/{sync["id"]}/history')
    removed=history['retained'][0];assert removed['file_retained']
    assert stack.request('POST',f'/workspace/syncs/{sync["id"]}/tracks/{removed["id"]}/restore')['redownload'] is False
    stack.request('POST',f'/youtube/syncs/{sync["id"]}/run')
    wait(lambda:len(stack.tracks(sync))==2)
    state=stack.request('POST','/workspace/profiles/-2/preview',{'sync_ids':[sync['id']]})
    assert state['redownload_count']==2
    stack.request('POST','/workspace/profiles/apply',{'token':state['token']})
    wait(lambda:all(t['status']=='complete' and t['file_format']=='flac' for t in stack.tracks(sync)))
    assert len(list(directory.glob('*.m4a')))==2 # Previous formats are retained.
    assert len(list(directory.glob('*.flac')))==2
    assert stack.request('GET',f'/workspace/syncs/{sync["id"]}/history')['events'][0]['kind']=='profile'


def test_progress_stream_does_not_hold_other_api_requests_while_redis_waits(stack):
    code = "from app.database import SessionLocal; from app.models import DownloadJob; from app.api.queue import _redis; s=SessionLocal(); jobs=[DownloadJob(youtube_id=f'perf-stream-{i}',status='pending') for i in range(20)]; s.add_all(jobs); s.commit(); _redis.mset({f'job:{j.id}:progress':'45' for j in jobs}); s.close()"
    stack.docker('exec',stack.name+'-api','python','-c',code)
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f'http://127.0.0.1:{stack.port}/api/v1/queue/events',timeout=10) as stream:
        assert stream.headers['X-Accel-Buffering']=='no'
        events=json.loads(stream.readline().decode().removeprefix('data: '))
        selected=[event for event in events if event['youtube_id'].startswith('perf-stream-')]
        assert len(selected)==20 and all(event['progress_pct']==45 for event in selected)
        stream.readline() # SSE blank separator
        stack.docker('exec',stack.name+'-redis','redis-cli','CLIENT','PAUSE','5000','ALL')
        time.sleep(1.3) # The next SSE tick is now waiting for Redis.
        started=time.monotonic()
        assert isinstance(stack.request('GET','/youtube/syncs'),list)
        elapsed=time.monotonic()-started
        assert elapsed<2, f'API blocked by progress stream for {elapsed:.2f}s'
        assert stream.readline().startswith(b'data: ')
    stack.docker('exec',stack.name+'-api','python','-c',"from app.database import SessionLocal; from app.models import DownloadJob; s=SessionLocal(); s.query(DownloadJob).filter(DownloadJob.youtube_id.like('perf-stream-%')).delete(synchronize_session=False); s.commit(); s.close()")


def test_large_sync_details_use_bounded_pages_and_search_on_real_database(stack):
    code = "from app.database import SessionLocal; from app.models import YoutubePlaylistSync,PlaylistSyncTrack; s=SessionLocal(); p=YoutubePlaylistSync(playlist_id='PLlargepages',playlist_name='Large page test',enabled=False); s.add(p); s.flush(); s.add_all([PlaylistSyncTrack(playlist_sync_id=p.id,youtube_id=f'pg-{i}',title=f'Track {i}',artist='Artist',position=i,status='failed' if i%3==0 else 'complete') for i in range(6000)]); s.commit(); print(p.id); s.close()"
    sid=int(stack.docker('exec',stack.name+'-api','python','-c',code).splitlines()[-1])
    first=stack.request('GET',f'/youtube/syncs/{sid}/tracks/page')
    second=stack.request('GET',f'/youtube/syncs/{sid}/tracks/page?offset=50')
    assert first['total']==second['total']==6000
    assert len(first['items'])==len(second['items'])==50
    assert not set(t['id'] for t in first['items'])&set(t['id'] for t in second['items'])
    selected=stack.request('GET',f'/youtube/syncs/{sid}/tracks/page?search=99&status=failed')
    assert selected['total']>0
    assert all('99' in t['title'] and t['status']=='failed' for t in selected['items'])
    assert len(stack.request('GET',f'/youtube/syncs/{sid}/tracks'))==6000


def test_replace_saved_music_and_fallback_in_real_worker(stack):
    request = stack.request
    root = "/workspace/redownload"
    song = "local-tone1"
    sync_song = "playlist-tone"
    saved = request("GET", "/settings")
    request("PATCH", "/settings", {
        "default_audio_format": "mp3", "default_audio_quality": "128",
        "flac_fallback": "mp3", "flac_fallback_quality": "256",
    })
    try:
        stack.remote("PLquality", [sync_song])
        sync = stack.add("PLquality")
        request("POST", "/urls", {"url": "https://youtu.be/" + song, "sync_enabled": False})
        track = wait(lambda: next((t for t in request("GET", "/tracks") if t["youtube_id"] == song), None))
        url = "/tracks/" + str(track["id"])
        wait(lambda: stack.tracks(sync) and stack.tracks(sync)[0]["status"] == "complete")
        item = stack.tracks(sync)[0]
        assert track["file_bitrate_kbps"] == item["file_bitrate_kbps"] == 128
        request("PATCH", url, {"title": "編集済みの曲", "artist": "Local"})
        targets = {"track_ids": [track["id"]], "sync_ids": [sync["id"]]}
        settings = {**targets, "audio_format": "mp3", "audio_quality": "320"}
        plan = request("POST", root + "/preview", settings)
        assert plan["redownload_count"] == 2 and plan["existing_bytes"] > 0
        directory = stack.root / "downloads"
        before = {path: path.read_bytes() for vid in (song, sync_song) for path in directory.rglob(vid + ".mp3")}
        assert len(before) == 2
        gate = stack.hold(song)
        apply = {"token": plan["token"]}
        result = request("POST", root + "/apply", apply)
        assert result == {"queued": 2, "dispatch_errors": 0}
        assert request("POST", root + "/apply", apply) == result
        wait(lambda: request("GET", url)["redownload_status"] == "downloading")
        old = next(path for path in before if path.stem == song)
        assert old.read_bytes() == before[old]
        gate.unlink()
        wait(lambda: request("GET", url)["file_bitrate_kbps"] == 320 and
             stack.tracks(sync)[0]["file_bitrate_kbps"] == 320)
        assert all(path.stat().st_size > len(contents) for path, contents in before.items())
        assert request("POST", root + "/preview", settings)["same_count"] == 2
        assert stack.starts(song) == stack.starts(sync_song) == 2
        (stack.root / "fixtures" / ("no-flac-" + sync_song)).touch()
        plan = request("POST", root + "/preview", {**targets, "audio_format": "flac", "audio_quality": "best"})
        assert plan["options"]["flac_fallback"] == "mp3"
        request("POST", root + "/apply", {"token": plan["token"]})
        wait(lambda: request("GET", url)["file_format"] == "flac" and
             stack.tracks(sync)[0]["fallback_from"] == "flac")
        new = request("GET", url)
        assert new["title"] == "編集済みの曲" and new["artist"] == "Local"
        assert new["redownload_status"] is None and new["file_quality"] == "best"
        assert old.is_file() and old.with_suffix(".flac").read_bytes().startswith(b"fLaC")
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(new["download_url"], timeout=5) as file:
            assert file.read(4) == b"fLaC" and file.headers["Content-Type"] == "audio/flac"
            assert "filename*=UTF-8''" in file.headers["Content-Disposition"]
        fallback = stack.tracks(sync)[0]
        assert fallback["file_format"] == "mp3" and fallback["file_bitrate_kbps"] == 256
        assert fallback["id"] == item["id"] and fallback["file_quality"] == "256"
        assert not list(directory.rglob(sync_song + ".flac"))
        unchanged = next(s for s in request("GET", "/youtube/syncs") if s["id"] == sync["id"])
        assert unchanged["audio_quality"] == "128" and unchanged["audio_format"] == "mp3"
    finally:
        request("PATCH", "/settings", {key: saved[key] for key in (
            "default_audio_quality", "default_audio_format", "flac_fallback", "flac_fallback_quality",
        )})


def test_youtube_rate_serializes_library_redownload_and_playlist(stack):
    request = stack.request
    song, playlist_song = "rate-tone01", "rate-tone02"
    request("POST", "/urls", {"url": "https://youtu.be/" + song, "sync_enabled": False,
                              "audio_format": "mp3", "audio_quality": "128"})
    track = wait(lambda: next((t for t in request("GET", "/tracks") if t["youtube_id"] == song), None))
    gate = stack.hold(song)
    try:
        plan = request("POST", "/workspace/redownload/preview", {
            "track_ids": [track["id"]], "audio_format": "mp3", "audio_quality": "256",
        })
        request("POST", "/workspace/redownload/apply", {"token": plan["token"]})
        wait(lambda: stack.starts(song) == 2)
        stack.remote("PLrate", [playlist_song, "rate-tone03"])
        sync = stack.add("PLrate")
        wait(lambda: len(stack.tracks(sync)) == 2)
        # The interval expires before the download finishes. The other worker
        # must still wait for the renewable lease (test TTL is six seconds).
        time.sleep(6.5)
        assert all(t["status"] == "pending" for t in stack.tracks(sync))
        assert stack.starts(playlist_song) == stack.starts("rate-tone03") == 0
    finally:
        gate.unlink(missing_ok=True)
    wait(lambda: all(t["status"] == "complete" for t in stack.tracks(sync)))
    assert request("GET", "/tracks/" + str(track["id"]))["file_bitrate_kbps"] == 256
    events = [json.loads(line) for line in (stack.root / "fixtures" / "timings.jsonl").read_text().splitlines()]
    starts = [e["time"] for e in events if e["id"] in {song, playlist_song, "rate-tone03"}]
    assert len(starts) == 4
    assert all(b - a >= 0.9 for a, b in zip(starts, starts[1:]))


@pytest.fixture(scope="module")
def account(stack):
    stack.start_app("playlists")
    stack.request("POST", "/youtube/auth/token", {"access_token": "fixture-token", "expires_in": 3600})
    return stack


def test_youtube_rate_refusal_blocks_yt_dlp_but_api_sync_continues_and_downloads_resume(account):
    stack = account
    request = stack.request
    song, second = "limit-tone1", "limit-tone2"
    blocked = stack.root / "fixtures" / ("refuse-" + song)
    request("PATCH", "/settings", {"youtube_cooldown_minutes": 1})
    blocked.touch()
    try:
        request("POST", "/urls", {"url": "https://youtu.be/" + song, "sync_enabled": False})
        wait(lambda: request("GET", "/youtube/rate")["status_code"] == 403)
        blocked.unlink()
        assert 50 <= request("GET", "/youtube/rate")["remaining_seconds"] <= 60
        stack.remote("PLblocked", [second])
        with pytest.raises(urllib.error.HTTPError) as error:
            stack.add("PLblocked")
        assert error.value.code == 429 and int(error.value.headers["Retry-After"]) > 0
        request("POST", "/urls", {"url": "https://youtu.be/" + second, "sync_enabled": False})
        wait(lambda: any(j["youtube_id"] == song and j["status"] == "pending"
                         for j in request("GET", "/queue")))
        assert stack.starts(song) == 1 and stack.starts(second) == 0
        # Fill every ETA slot on the downloader. Account reads and initial,
        # manual and Beat-triggered API syncs still need to make progress.
        songs = [f"api-tone-{i}" for i in range(6)]
        stack.remote("PLaccount", songs[:4])
        listing = request("GET", "/youtube/playlists?include_durations=false")
        assert listing[0]["playlist_id"] == "PLaccount"
        sync = request("POST", "/youtube/syncs", {
            "source_type": "api", "playlist_id": "PLaccount", "playlist_name": "My library"
        })
        wait(lambda: len(stack.tracks(sync)) == 4)
        wait(lambda: int(stack.docker("exec", stack.name+"-redis", "redis-cli", "hlen", "unacked")) >= 4)
        stack.remote("PLaccount", songs[:5])
        request("POST", f"/youtube/syncs/{sync['id']}/run")
        wait(lambda: len(stack.tracks(sync)) == 5)
        assert request("GET", "/youtube/playlists/PLaccount/duration")["total_duration_secs"] == 300
        stack.remote("PLaccount", songs)
        stack.docker("exec", stack.name+"-api", "python", "-c", """
from app.tasks.celery_app import celery_app
check = celery_app.conf.beat_schedule["check-youtube-playlist-sync"]
celery_app.send_task(check["task"], kwargs=check["kwargs"], **check["options"])
""")
        wait(lambda: len(stack.tracks(sync)) == 6)
        assert request("GET", "/youtube/rate?include_api=true")["data_api"]["remaining_seconds"] == 0
        assert request("GET", "/youtube/rate")["status_code"] == 403
        assert all(t["status"] == "pending" for t in stack.tracks(sync))
        delivery = request("GET", f"/workspace/syncs/{sync['id']}/delivery")
        assert delivery["total"] == 6 and delivery["downloading"] == 0
        assert not any(stack.starts(vid) for vid in songs)
        wait(lambda: {song, second}.issubset(t["youtube_id"] for t in request("GET", "/tracks")), timeout=85)
        wait(lambda: all(t["status"] == "complete" for t in stack.tracks(sync)))
        assert all(stack.starts(vid) == 1 for vid in songs)
        assert request("GET", "/youtube/rate") == {"status_code": None, "remaining_seconds": 0}
        assert stack.starts(song) == 2 and stack.starts(second) == 1
    finally:
        blocked.unlink(missing_ok=True)
        stack.docker("exec", stack.name + "-redis", "redis-cli", "del", "lmp:youtube:pause", "lmp:youtube:strikes")
        request("PATCH", "/settings", {"youtube_cooldown_minutes": 15})


def test_data_api_quota_stops_only_account_requests(account):
    stack = account
    request = stack.request
    quota = stack.root / "fixtures" / "quota"
    log = stack.root / "fixtures" / "data-api.log"
    quota.touch()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            request("GET", "/youtube/playlists?include_durations=false")
        assert error.value.code == 429 and int(error.value.headers["Retry-After"]) == 4200
        calls = log.read_text()
        with pytest.raises(urllib.error.HTTPError) as blocked:
            request("GET", "/youtube/playlists/PLaccount/duration")
        assert blocked.value.code == 429 and log.read_text() == calls
        assert request("GET", "/youtube/rate") == {"status_code": None, "remaining_seconds": 0}
        stack.remote("PLurlonly", ["api-free"])
        sync = stack.add("PLurlonly")
        wait(lambda: stack.tracks(sync) and stack.tracks(sync)[0]["status"] == "complete")
        assert stack.starts("api-free") == 1
        paused = request("GET", "/youtube/rate?include_api=true")["data_api"]
        assert paused["status_code"] == 403 and 4100 < paused["remaining_seconds"] <= 4200
    finally:
        quota.unlink(missing_ok=True)
        stack.docker("exec", stack.name+"-redis", "redis-cli", "del",
                     "lmp:youtube:api:pause", "lmp:youtube:api:strikes")


def test_youtube_rate_exponential_pause_and_retry_after_across_processes(stack):
    """Run the real Lua scripts, then read their results from the API process."""
    cmd = """
import json
from app.services import youtube_rate as rate
from app.database import SessionLocal
with SessionLocal() as db:
    delays = [rate.record_refusal(db, 403).seconds for _ in range(5)]
    longer = rate.record_refusal(db, 429, 10800).seconds
    preserved = rate.record_refusal(db, 403).seconds
    api_delays = [rate.record_refusal(db, 429, scope=rate.Scope.DATA_API).seconds for _ in range(2)]
    print(json.dumps([delays, longer, preserved, api_delays]))
"""
    try:
        result = stack.docker("exec", stack.name + "-worker", "python", "-c", cmd)
        assert json.loads(result.splitlines()[-1]) == [[900, 1800, 3600, 7200, 7200], 10800, 10800, [900, 1800]]
        blocked = stack.request("GET", "/youtube/rate?include_api=true")
        assert 1790 <= blocked["data_api"]["remaining_seconds"] <= 1800
        assert blocked["status_code"] == 429 and 10790 <= blocked["remaining_seconds"] <= 10800
        with pytest.raises(urllib.error.HTTPError) as response:
            stack.add("PLnotreachable")
        assert response.value.code == 429
        assert int(response.value.headers["Retry-After"]) > 10780
    finally:
        stack.docker("exec", stack.name + "-redis", "redis-cli", "del", "lmp:youtube:pause", "lmp:youtube:strikes",
                     "lmp:youtube:api:pause", "lmp:youtube:api:strikes")


def test_youtube_rate_large_batch_keeps_unstarted_songs_in_broker(stack):
    request = stack.request
    songs = [f"bulk-rate-{i}" for i in range(100)]
    stack.remote("PLrateBulk", songs)
    # Either worker can win the race for the first slot.
    first = stack.hold("all")
    sync = stack.add("PLrateBulk")
    try:
        wait(lambda: any(t["status"] == "downloading" for t in stack.tracks(sync)))
        wait(lambda: len(stack.tracks(sync)) == len(songs))
        request("PATCH", "/settings", {"youtube_download_interval_seconds": 25})
        first.unlink()
        wait(lambda: any(t["status"] == "complete" for t in stack.tracks(sync)))
        # Once the four ETA slots are occupied the rest of the batch stays in
        # the broker instead of being republished once per song on each gap.
        def queued():
            script = "local n = 0 for _, q in ipairs(redis.call('keys','downloads*')) do n = n + redis.call('llen', q) end return n"
            return int(stack.docker("exec", stack.name + "-redis", "redis-cli", "eval", script, "0"))
        wait(lambda: int(stack.docker("exec", stack.name + "-redis", "redis-cli", "hlen", "unacked")) >= 4)
        assert queued() >= 90
        tracks = stack.tracks(sync)
        assert sum(t["status"] == "pending" for t in tracks) == 99
        assert all(t["status"] != "failed" for t in tracks)
    finally:
        first.unlink(missing_ok=True)
        request("PATCH", f'/youtube/syncs/{sync["id"]}', {"enabled":False})
        request("PATCH", "/settings", {"youtube_download_interval_seconds": 1})
