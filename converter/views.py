import os
import json
import time
import uuid
import tempfile
import threading
from django.shortcuts import render
from django.http import JsonResponse, FileResponse, HttpResponseBadRequest, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
import yt_dlp


# ── Task state store ──────────────────────────────────────────────────────────
# { task_id: { progress_dict } }
TASK_PROGRESS = {}
# { task_id: { 'cancel': bool, 'pause': threading.Event } }
TASK_CONTROL  = {}
STORE_LOCK    = threading.Lock()


def _init_task(task_id):
    with STORE_LOCK:
        TASK_PROGRESS[task_id] = {
            'status': 'starting', 'phase': 'Connecting...',
            'percent': 0, 'speed': None, 'eta': None,
            'downloaded': 0, 'total': None,
        }
        TASK_CONTROL[task_id] = {
            'cancel': False,
            'pause':  threading.Event(),
        }
        TASK_CONTROL[task_id]['pause'].set()   # not paused initially


def _update_progress(task_id, data):
    with STORE_LOCK:
        if task_id in TASK_PROGRESS:
            TASK_PROGRESS[task_id].update(data)


def _get_progress(task_id):
    with STORE_LOCK:
        return dict(TASK_PROGRESS.get(task_id, {}))


def _cleanup_task(task_id):
    with STORE_LOCK:
        TASK_PROGRESS.pop(task_id, None)
        TASK_CONTROL.pop(task_id, None)


def _is_cancelled(task_id):
    with STORE_LOCK:
        return TASK_CONTROL.get(task_id, {}).get('cancel', False)


def _wait_if_paused(task_id):
    """Blocks the calling thread while the task is paused."""
    ctrl = None
    with STORE_LOCK:
        ctrl = TASK_CONTROL.get(task_id)
    if ctrl:
        ctrl['pause'].wait()   # blocks until event is set (i.e. not paused)


# ── Views ─────────────────────────────────────────────────────────────────────

def index(request):
    return render(request, 'converter/index.html')


# ── Video info ────────────────────────────────────────────────────────────────

@csrf_exempt
@require_http_methods(["POST"])
def video_info(request):
    try:
        body = json.loads(request.body)
        url  = body.get('url', '').strip()
    except (json.JSONDecodeError, AttributeError):
        return HttpResponseBadRequest('Invalid JSON')

    if not url:
        return JsonResponse({'error': 'URL is required'}, status=400)

    ydl_opts = {'quiet': True, 'no_warnings': True}

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        # Detect playlist
        if info.get('_type') == 'playlist':
            entries = info.get('entries', [])
            videos  = []
            for e in entries:
                if e:
                    dur = e.get('duration', 0) or 0
                    videos.append({
                        'id':        e.get('id', ''),
                        'title':     e.get('title', 'Unknown'),
                        'thumbnail': e.get('thumbnail', ''),
                        'duration':  f"{int(dur//60)}:{int(dur%60):02d}",
                        'url':       e.get('webpage_url') or f"https://www.youtube.com/watch?v={e.get('id','')}",
                    })
            return JsonResponse({
                'type':       'playlist',
                'title':      info.get('title', 'Playlist'),
                'uploader':   info.get('uploader', 'Unknown'),
                'count':      len(videos),
                'videos':     videos,
            })

        # Single video
        formats = info.get('formats', [])
        video_qualities = {}

        for f in formats:
            if f.get('vcodec') != 'none' and f.get('acodec') != 'none':
                h = f.get('height')
                if h and h not in video_qualities:
                    video_qualities[h] = {'format_id': f['format_id'], 'label': f'{h}p',
                                          'ext': f.get('ext','mp4'),
                                          'filesize': f.get('filesize') or f.get('filesize_approx')}

        for f in formats:
            if f.get('vcodec') != 'none' and f.get('acodec') == 'none':
                h = f.get('height')
                if h and h not in video_qualities:
                    video_qualities[h] = {'format_id': f['format_id'], 'label': f'{h}p',
                                          'ext': 'mp4',
                                          'filesize': f.get('filesize') or f.get('filesize_approx')}

        audio_qualities = [
            {'format_id': 'bestaudio', 'label': 'Best Quality', 'bitrate': 'Best'},
            {'format_id': '128k',      'label': '128 kbps',     'bitrate': '128'},
            {'format_id': '192k',      'label': '192 kbps',     'bitrate': '192'},
            {'format_id': '320k',      'label': '320 kbps',     'bitrate': '320'},
        ]

        sorted_video = sorted(video_qualities.values(),
                              key=lambda x: int(x['label'].replace('p','')), reverse=True)

        dur     = info.get('duration', 0)
        minutes = int(dur // 60)
        seconds = int(dur % 60)

        return JsonResponse({
            'type':            'video',
            'title':           info.get('title', 'Unknown'),
            'thumbnail':       info.get('thumbnail', ''),
            'duration':        f'{minutes}:{seconds:02d}',
            'uploader':        info.get('uploader', 'Unknown'),
            'view_count':      info.get('view_count', 0),
            'video_qualities': sorted_video[:8],
            'audio_qualities': audio_qualities,
        })

    except yt_dlp.utils.DownloadError as e:
        return JsonResponse({'error': str(e)}, status=400)
    except Exception as e:
        return JsonResponse({'error': f'Failed to fetch info: {str(e)}'}, status=500)


# ── Task control endpoints ────────────────────────────────────────────────────

@csrf_exempt
@require_http_methods(["POST"])
def task_control(request, task_id):
    try:
        body   = json.loads(request.body)
        action = body.get('action')   # 'cancel' | 'pause' | 'resume'
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    with STORE_LOCK:
        ctrl = TASK_CONTROL.get(task_id)

    if not ctrl:
        return JsonResponse({'error': 'Task not found'}, status=404)

    if action == 'cancel':
        with STORE_LOCK:
            ctrl['cancel'] = True
        ctrl['pause'].set()   # unblock if paused so the hook can see cancel
        _update_progress(task_id, {'status': 'cancelled', 'phase': 'Cancelled by user'})
        return JsonResponse({'ok': True})

    elif action == 'pause':
        ctrl['pause'].clear()   # block the progress hook
        _update_progress(task_id, {'status': 'paused', 'phase': 'Paused'})
        return JsonResponse({'ok': True})

    elif action == 'resume':
        ctrl['pause'].set()     # unblock
        _update_progress(task_id, {'status': 'downloading', 'phase': 'Resuming...'})
        return JsonResponse({'ok': True})

    return JsonResponse({'error': 'Unknown action'}, status=400)


# ── SSE progress stream ───────────────────────────────────────────────────────

def progress_stream(request, task_id):
    def event_generator():
        waited = 0
        while task_id not in TASK_PROGRESS and waited < 30:
            time.sleep(0.2); waited += 0.2

        last_sent = None
        idle = 0

        while True:
            data   = _get_progress(task_id)
            status = data.get('status', 'waiting')

            if data != last_sent:
                yield f"data: {json.dumps(data)}\n\n"
                last_sent = dict(data)
                idle = 0
            else:
                idle += 1

            if status in ('finished', 'error', 'cancelled'):
                yield f"data: {json.dumps(data)}\n\n"
                break
            if idle > 600:
                yield f"data: {json.dumps({'status': 'timeout'})}\n\n"
                break

            time.sleep(0.2)

    resp = StreamingHttpResponse(event_generator(), content_type='text/event-stream')
    resp['Cache-Control']      = 'no-cache'
    resp['X-Accel-Buffering']  = 'no'
    return resp


# ── Download (single video) ───────────────────────────────────────────────────

class DownloadCancelled(Exception):
    pass


def _make_progress_hook(task_id, fmt, stream_counter):
    def hook(d):
        # Check pause first (blocks thread while paused)
        _wait_if_paused(task_id)

        # Check cancel
        if _is_cancelled(task_id):
            raise DownloadCancelled("Cancelled by user")

        status = d.get('status')

        if status == 'downloading':
            downloaded = d.get('downloaded_bytes', 0) or 0
            total      = d.get('total_bytes') or d.get('total_bytes_estimate')
            speed      = d.get('speed')
            eta        = d.get('eta')
            percent    = (downloaded / total * 100) if total else 0

            if fmt == 'mp4':
                phase = 'Downloading video...' if stream_counter['n'] == 0 else 'Downloading audio...'
            else:
                phase = 'Downloading audio...'

            _update_progress(task_id, {
                'status': 'downloading', 'phase': phase,
                'percent': round(percent, 1),
                'speed': round(speed) if speed else None,
                'eta': int(eta) if eta else None,
                'downloaded': downloaded, 'total': total,
            })

        elif status == 'finished':
            stream_counter['n'] += 1
            if fmt == 'mp4' and stream_counter['n'] == 1:
                _update_progress(task_id, {
                    'status': 'downloading', 'phase': 'Downloading audio...',
                    'percent': 50, 'speed': None, 'eta': None,
                })
            else:
                label = 'Converting with FFmpeg...' if fmt == 'mp3' else 'Merging streams...'
                _update_progress(task_id, {
                    'status': 'processing', 'phase': label,
                    'percent': 95, 'speed': None, 'eta': None,
                })

        elif status == 'error':
            _update_progress(task_id, {'status': 'error', 'phase': 'Download error'})

    return hook


def _build_ydl_opts(fmt, quality, audio_bitrate, output_template, hook):
    if fmt == 'mp3':
        bitrate_map = {'bestaudio': '192', '128k': '128', '192k': '192', '320k': '320'}
        bitrate = bitrate_map.get(quality, audio_bitrate)
        return {
            'format': 'bestaudio/best',
            'outtmpl': output_template,
            'quiet': True, 'no_warnings': True,
            'progress_hooks': [hook],
            'postprocessors': [{'key': 'FFmpegExtractAudio',
                                'preferredcodec': 'mp3', 'preferredquality': bitrate}],
        }
    else:
        if quality and quality.replace('p','').isdigit():
            h = quality.replace('p','')
            fmt_str = f'bestvideo[height<={h}]+bestaudio/best[height<={h}]/best'
        else:
            fmt_str = 'bestvideo+bestaudio/best'
        return {
            'format': fmt_str,
            'outtmpl': output_template,
            'quiet': True, 'no_warnings': True,
            'merge_output_format': 'mp4',
            'progress_hooks': [hook],
        }


@csrf_exempt
@require_http_methods(["POST"])
def download(request):
    try:
        body    = json.loads(request.body)
        url     = body.get('url','').strip()
        fmt     = body.get('format','mp3').lower()
        quality = body.get('quality','bestaudio')
        task_id = body.get('task_id', str(uuid.uuid4()))
        audio_bitrate = body.get('bitrate','192')
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    if not url:
        return JsonResponse({'error': 'URL is required'}, status=400)

    _init_task(task_id)

    tmp_dir         = tempfile.mkdtemp()
    output_template = os.path.join(tmp_dir, '%(title)s.%(ext)s')
    stream_counter  = {'n': 0}
    hook            = _make_progress_hook(task_id, fmt, stream_counter)
    ydl_opts        = _build_ydl_opts(fmt, quality, audio_bitrate, output_template, hook)

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info  = ydl.extract_info(url, download=True)
            title = info.get('title', 'download')

        if _is_cancelled(task_id):
            return JsonResponse({'error': 'Cancelled'}, status=400)

        files = os.listdir(tmp_dir)
        if not files:
            _update_progress(task_id, {'status': 'error', 'phase': 'No output file'})
            return JsonResponse({'error': 'No file produced'}, status=500)

        filepath   = os.path.join(tmp_dir, files[0])
        ext        = 'mp3' if fmt == 'mp3' else 'mp4'
        safe_title = "".join(c for c in title if c.isalnum() or c in (' ','-','_')).rstrip()
        filename   = f"{safe_title}.{ext}"

        _update_progress(task_id, {
            'status': 'finished', 'phase': 'Done! Sending file...',
            'percent': 100, 'speed': None, 'eta': 0,
        })

        response = FileResponse(open(filepath,'rb'),
                                content_type='audio/mpeg' if fmt=='mp3' else 'video/mp4',
                                as_attachment=True, filename=filename)

        def cleanup():
            time.sleep(90)
            try: os.remove(filepath); os.rmdir(tmp_dir); _cleanup_task(task_id)
            except: pass

        threading.Thread(target=cleanup, daemon=True).start()
        return response

    except DownloadCancelled:
        _update_progress(task_id, {'status': 'cancelled', 'phase': 'Cancelled'})
        return JsonResponse({'error': 'Cancelled'}, status=400)
    except yt_dlp.utils.DownloadError as e:
        _update_progress(task_id, {'status': 'error', 'phase': str(e)})
        return JsonResponse({'error': str(e)}, status=400)
    except Exception as e:
        _update_progress(task_id, {'status': 'error', 'phase': str(e)})
        return JsonResponse({'error': str(e)}, status=500)


# ── Playlist download ─────────────────────────────────────────────────────────

@csrf_exempt
@require_http_methods(["POST"])
def download_playlist(request):
    """
    Accepts a list of video URLs and downloads them one by one.
    Reports overall + per-video progress via TASK_PROGRESS.
    """
    try:
        body    = json.loads(request.body)
        videos  = body.get('videos', [])    # list of { url, title }
        fmt     = body.get('format', 'mp3').lower()
        quality = body.get('quality', 'bestaudio')
        task_id = body.get('task_id', str(uuid.uuid4()))
        audio_bitrate = body.get('bitrate', '192')
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    if not videos:
        return JsonResponse({'error': 'No videos provided'}, status=400)

    _init_task(task_id)

    total_videos = len(videos)
    results = []   # will contain { title, filename, success, error }

    _update_progress(task_id, {
        'status': 'downloading',
        'phase': f'Starting playlist (0/{total_videos})...',
        'percent': 0,
        'current_video': 0,
        'total_videos': total_videos,
        'playlist_mode': True,
    })

    tmp_dir = tempfile.mkdtemp()

    try:
        for idx, video in enumerate(videos):
            if _is_cancelled(task_id):
                break

            url   = video.get('url', '')
            vtitle = video.get('title', f'Video {idx+1}')

            _update_progress(task_id, {
                'status': 'downloading',
                'phase': f'[{idx+1}/{total_videos}] {vtitle[:40]}',
                'percent': round(idx / total_videos * 100, 1),
                'current_video': idx + 1,
                'total_videos': total_videos,
                'current_title': vtitle,
                'speed': None, 'eta': None,
                'downloaded': 0, 'total': None,
                'playlist_mode': True,
            })

            video_tmp   = tempfile.mkdtemp(dir=tmp_dir)
            out_tmpl    = os.path.join(video_tmp, '%(title)s.%(ext)s')
            sc          = {'n': 0}

            def make_hook(tid, f, counter):
                def hook(d):
                    _wait_if_paused(tid)
                    if _is_cancelled(tid):
                        raise DownloadCancelled()
                    if d.get('status') == 'downloading':
                        downloaded = d.get('downloaded_bytes', 0) or 0
                        total      = d.get('total_bytes') or d.get('total_bytes_estimate')
                        speed      = d.get('speed')
                        eta        = d.get('eta')
                        percent_v  = (downloaded / total * 100) if total else 0
                        # Overall percent = done videos + fraction of current
                        overall = round((idx + percent_v/100) / total_videos * 100, 1)
                        _update_progress(tid, {
                            'status': 'downloading',
                            'phase': f'[{idx+1}/{total_videos}] {vtitle[:35]}...',
                            'percent': overall,
                            'video_percent': round(percent_v, 1),
                            'speed': round(speed) if speed else None,
                            'eta': int(eta) if eta else None,
                            'downloaded': downloaded,
                            'total': total,
                            'current_video': idx + 1,
                            'total_videos': total_videos,
                            'playlist_mode': True,
                        })
                return hook

            hook     = make_hook(task_id, fmt, sc)
            ydl_opts = _build_ydl_opts(fmt, quality, audio_bitrate, out_tmpl, hook)

            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    real_title = info.get('title', vtitle)

                files = os.listdir(video_tmp)
                if files:
                    ext        = 'mp3' if fmt == 'mp3' else 'mp4'
                    safe_title = "".join(c for c in real_title if c.isalnum() or c in (' ','-','_')).rstrip()
                    results.append({'title': real_title, 'success': True,
                                    'filepath': os.path.join(video_tmp, files[0]),
                                    'filename': f'{safe_title}.{ext}'})
                else:
                    results.append({'title': vtitle, 'success': False, 'error': 'No file produced'})

            except DownloadCancelled:
                break
            except Exception as e:
                results.append({'title': vtitle, 'success': False, 'error': str(e)})

        if _is_cancelled(task_id):
            _update_progress(task_id, {'status': 'cancelled', 'phase': 'Cancelled', 'playlist_mode': True})
            return JsonResponse({'error': 'Cancelled'}, status=400)

        # All videos done — create a zip
        import zipfile
        zip_path = os.path.join(tmp_dir, 'playlist.zip')

        _update_progress(task_id, {
            'status': 'processing', 'phase': 'Creating ZIP archive...',
            'percent': 98, 'playlist_mode': True,
        })

        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_STORED) as zf:
            for r in results:
                if r.get('success') and os.path.exists(r['filepath']):
                    zf.write(r['filepath'], r['filename'])

        _update_progress(task_id, {
            'status': 'finished', 'phase': 'Done! Sending ZIP...',
            'percent': 100, 'playlist_mode': True,
        })

        success_count = sum(1 for r in results if r.get('success'))

        response = FileResponse(
            open(zip_path, 'rb'),
            content_type='application/zip',
            as_attachment=True,
            filename='playlist.zip',
        )

        def cleanup():
            time.sleep(120)
            try:
                import shutil
                shutil.rmtree(tmp_dir, ignore_errors=True)
                _cleanup_task(task_id)
            except: pass

        threading.Thread(target=cleanup, daemon=True).start()
        return response

    except Exception as e:
        _update_progress(task_id, {'status': 'error', 'phase': str(e)})
        return JsonResponse({'error': str(e)}, status=500)
