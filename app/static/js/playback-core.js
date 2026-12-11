/* Nomad Pi 2.x playback adapter.
 *
 * Loaded after app_legacy.js. It keeps the existing player controls/UI but
 * replaces media source selection with /api/playback/start, short-lived stream
 * tickets and HLS where required.
 */
(() => {
    if (typeof playVideo !== 'function' || typeof stopVideo !== 'function') return;

    const HLS_VERSION = '1.6.16';
    const DEVICE_KEY = 'nomad_playback_device_id';
    const legacyPlayVideo = playVideo;
    const legacyStopVideo = stopVideo;
    const legacyUpdateScrub = typeof updateScrub === 'function' ? updateScrub : null;
    const legacySaveProgress = typeof saveProgress === 'function' ? saveProgress : null;
    const legacyReconnectVideo = typeof reconnectVideo === 'function' ? reconnectVideo : null;

    const Core = {
        current: null,
        hlsPromise: null,
        seeking: false,
    };
    window.NomadPlaybackCore = Core;

    function deviceId() {
        let id = localStorage.getItem(DEVICE_KEY);
        if (!id) {
            id = (window.crypto?.randomUUID?.() || `web-${Date.now()}-${Math.random().toString(16).slice(2)}`);
            localStorage.setItem(DEVICE_KEY, id);
        }
        return id;
    }

    function canPlay(el, mime) {
        try {
            const result = el.canPlayType(mime);
            return result === 'probably' || result === 'maybe';
        } catch {
            return false;
        }
    }

    function browserCapabilities() {
        const video = document.createElement('video');
        const audio = document.createElement('audio');
        const containers = new Set();
        const videoCodecs = new Set();
        const audioCodecs = new Set();

        if (canPlay(video, 'video/mp4')) containers.add('mp4');
        if (canPlay(video, 'video/webm')) containers.add('webm');
        if (canPlay(video, 'video/mp4; codecs="avc1.42E01E"')) videoCodecs.add('h264');
        if (canPlay(video, 'video/mp4; codecs="hvc1.1.6.L93.B0"')) videoCodecs.add('hevc');
        if (canPlay(video, 'video/webm; codecs="vp9"')) videoCodecs.add('vp9');
        if (canPlay(video, 'video/mp4; codecs="av01.0.05M.08"') ||
            canPlay(video, 'video/webm; codecs="av01.0.05M.08"')) videoCodecs.add('av1');

        if (canPlay(audio, 'audio/mp4')) containers.add('m4a');
        if (canPlay(audio, 'audio/mpeg')) containers.add('mp3');
        if (canPlay(audio, 'audio/flac')) containers.add('flac');
        if (canPlay(audio, 'audio/ogg')) containers.add('ogg');
        if (canPlay(audio, 'audio/ogg; codecs="opus"')) containers.add('opus');
        if (canPlay(audio, 'audio/wav')) containers.add('wav');

        if (canPlay(audio, 'audio/mp4; codecs="mp4a.40.2"')) audioCodecs.add('aac');
        if (canPlay(audio, 'audio/mpeg')) audioCodecs.add('mp3');
        if (canPlay(audio, 'audio/flac')) audioCodecs.add('flac');
        if (canPlay(audio, 'audio/ogg; codecs="opus"')) audioCodecs.add('opus');
        if (canPlay(audio, 'audio/ogg; codecs="vorbis"')) audioCodecs.add('vorbis');

        // Modern Apple devices support Dolby Digital / Dolby Digital Plus, but
        // Nomad previously never asked the browser about them. Runtime feature
        // detection keeps this cross-browser: only advertise Dolby when the
        // current browser explicitly reports that it can play the codec.
        const ac3Supported =
            canPlay(video, 'video/mp4; codecs="avc1.42E01E, ac-3"') ||
            canPlay(audio, 'audio/mp4; codecs="ac-3"') ||
            canPlay(audio, 'audio/ac3');
        const eac3Supported =
            canPlay(video, 'video/mp4; codecs="avc1.42E01E, ec-3"') ||
            canPlay(audio, 'audio/mp4; codecs="ec-3"') ||
            canPlay(audio, 'audio/eac3');
        if (ac3Supported) audioCodecs.add('ac3');
        if (eac3Supported) audioCodecs.add('eac3');

        // H.264/AAC MP4 is the safe fallback target for MSE/Hls.js. If a
        // browser's canPlayType implementation is overly conservative but it
        // exposes MediaSource, advertise those baseline codecs.
        if (window.MediaSource?.isTypeSupported?.('video/mp4; codecs="avc1.42E01E"')) {
            containers.add('mp4');
            videoCodecs.add('h264');
        }
        if (window.MediaSource?.isTypeSupported?.('audio/mp4; codecs="mp4a.40.2"')) {
            audioCodecs.add('aac');
        }

        return {
            containers: Array.from(containers),
            video_codecs: Array.from(videoCodecs),
            audio_codecs: Array.from(audioCodecs),
            subtitle_formats: ['vtt'],
            max_width: null,
            max_height: null,
            max_bitrate: null,
        };
    }

    function nativeHlsSupported(video) {
        return canPlay(video, 'application/vnd.apple.mpegurl') ||
               canPlay(video, 'application/x-mpegURL');
    }

    function legacyRawFallbackAllowed(path) {
        // Never throw containers such as MKV/TS/AVI at the old raw player after
        // the optimized backend failed. Safari rejecting that raw file hides
        // the useful server-side error and produces the misleading "Convert to
        // MP4" toast. Keep the emergency fallback only for plausible native
        // ISO-BMFF files.
        return ['mp4', 'm4v', 'mov'].includes(ext(path));
    }

    function storageIoFailure(err) {
        const message = String(err?.message || err || '');
        return /(input\/output error|\berrno\s*5\b|\beio\b|no such device|transport endpoint is not connected|stale file handle)/i.test(message);
    }

    let retirement = Promise.resolve();
    function retireSession(sessionId) {
        if (!sessionId) return retirement;
        const close = () => fetch(`${API}/playback/sessions/${encodeURIComponent(sessionId)}`, {
            method: 'DELETE',
            headers: authHeaders(),
            keepalive: true,
        }).then(response => {
            if (!response.ok && ![404,410].includes(response.status)) {
                console.warn('Playback retirement failed:', response.status);
            }
        }).catch(error => console.warn('Playback retirement failed:', error));
        retirement = retirement.then(close, close);
        return retirement;
    }

    function loadHlsLibrary() {
        if (window.Hls) return Promise.resolve(window.Hls);
        if (Core.hlsPromise) return Core.hlsPromise;

        Core.hlsPromise = new Promise((resolve, reject) => {
            const load = (src, fallback = false) => {
                const script = document.createElement('script');
                script.src = src;
                script.async = true;
                script.onload = () => window.Hls ? resolve(window.Hls) : reject(new Error('Hls.js did not initialise'));
                script.onerror = () => {
                    script.remove();
                    if (!fallback) {
                        load(`https://cdn.jsdelivr.net/npm/hls.js@${HLS_VERSION}/dist/hls.min.js`, true);
                    } else {
                        reject(new Error('Hls.js is unavailable offline; run the Nomad vendor-assets step while online'));
                    }
                };
                document.head.appendChild(script);
            };
            load('/vendor/hls/hls.min.js');
        }).catch(err => {
            Core.hlsPromise = null;
            throw err;
        });
        return Core.hlsPromise;
    }

    function absolutePosition() {
        const v = V?.el;
        if (!v) return 0;
        return Number(Core.current?.offset || 0) + Number(v.currentTime || 0);
    }

    function absoluteDuration() {
        const canonical = Number(Core.current?.sourceDuration || 0);
        if (canonical > 0 && isFinite(canonical)) return canonical;
        const v = V?.el;
        if (!v || !isFinite(v.duration)) return 0;
        return Number(Core.current?.offset || 0) + Number(v.duration || 0);
    }

    function stopHeartbeat(current) {
        if (current?.heartbeatTimer) {
            clearInterval(current.heartbeatTimer);
            current.heartbeatTimer = null;
        }
    }

    async function heartbeat(state) {
        const current = Core.current;
        const v = V?.el;
        if (!current || !v || current.closing) return;
        try {
            const result = await api(`/playback/sessions/${encodeURIComponent(current.id)}/heartbeat`, {
                method: 'POST',
                body: JSON.stringify({
                    position: absolutePosition(),
                    duration: absoluteDuration(),
                    state: state || (v.paused ? 'paused' : 'playing'),
                }),
            });
            if (Core.current === current && !current.sourceDuration) {
                const duration = Number(result?.session?.duration || 0);
                if (duration > 0 && isFinite(duration)) current.sourceDuration = duration;
            }
        } catch {
            // Heartbeats must never interrupt playback.
        }
    }

    function startHeartbeat(current) {
        stopHeartbeat(current);
        current.heartbeatTimer = setInterval(() => heartbeat(), 15000);
        const v = V?.el;
        if (!v) return;
        v.addEventListener('playing', () => { if (Core.current === current && !current.closing) heartbeat('playing'); });
        v.addEventListener('pause', () => { if (Core.current === current && !current.closing) heartbeat('paused'); });
        v.addEventListener('ended', () => {
            if (Core.current === current && !current.closing) {
                stopHeartbeat(current);
                retireSession(current.id);
            }
        });
    }

    function destroyHls(current) {
        if (!current?.hls) return;
        try { current.hls.destroy(); } catch {}
        current.hls = null;
    }

    async function attachHls(current, autoplay = true) {
        const video = V?.el;
        if (!video || !current || Core.current !== current) return;
        if (nativeHlsSupported(video)) {
            if (video.getAttribute('src') !== current.url) {
                video.src = current.url;
                video.load();
            }
            if (autoplay) video.play().catch(() => {});
            return;
        }

        const HlsCtor = await loadHlsLibrary();
        if (!V?.el || Core.current !== current) return;
        if (!HlsCtor.isSupported()) throw new Error('This browser does not expose MediaSource HLS support');

        destroyHls(current);
        video.pause();
        video.removeAttribute('src');
        video.load();

        const hls = new HlsCtor({
            enableWorker: true,
            lowLatencyMode: false,
            backBufferLength: 90,
            maxBufferLength: 60,
        });
        current.hls = hls;
        hls.attachMedia(video);
        hls.on(HlsCtor.Events.MEDIA_ATTACHED, () => hls.loadSource(current.url));
        hls.on(HlsCtor.Events.MANIFEST_PARSED, () => {
            if (autoplay && Core.current === current) video.play().catch(() => {});
        });
        hls.on(HlsCtor.Events.ERROR, (_event, data) => {
            if (!data?.fatal || Core.current !== current) return;
            if (data.type === HlsCtor.ErrorTypes.NETWORK_ERROR) {
                hls.startLoad();
            } else if (data.type === HlsCtor.ErrorTypes.MEDIA_ERROR) {
                hls.recoverMediaError();
            } else {
                toast(`Adaptive stream stopped: ${data.details || 'fatal HLS error'}`, 'error', 7000);
                destroyHls(current);
            }
        });
    }

    function runLegacyPlayer(path, url, at) {
        const originalStreamUrl = streamUrl;
        streamUrl = (candidate, extra = '') => {
            if (candidate === path && !extra) return url;
            return originalStreamUrl(candidate, extra);
        };
        try {
            legacyPlayVideo(path, at);
        } finally {
            streamUrl = originalStreamUrl;
        }
    }

    function cancelPreparation() {
        const active = Core.preparation;
        if (!active) return;
        active.cancelled = true;
        active.panel?.remove();
        Core.preparation = null;
    }

    function preparationPanel(state) {
        const panel = document.createElement('div');
        panel.setAttribute('role', 'dialog');
        panel.setAttribute('aria-label', 'Preparing seekable video');
        panel.setAttribute('aria-modal', 'true');
        panel.style.cssText = 'position:fixed;inset:0;z-index:400;background:rgba(0,0,0,.72);display:flex;align-items:center;justify-content:center;padding:24px';
        const card = document.createElement('div');
        card.style.cssText = 'width:min(100%,380px);padding:24px;border-radius:16px;background:#20212d;color:white';
        const title = document.createElement('strong');
        title.textContent = 'Preparing seekable video';
        const status = document.createElement('p');
        status.textContent = 'Remuxing video without re-encoding…';
        status.setAttribute('role', 'status');
        const progress = document.createElement('progress');
        progress.max = 100;
        progress.value = 0;
        progress.style.cssText = 'width:100%;margin:8px 0 16px';
        const note = document.createElement('p');
        note.textContent = 'First play creates a reusable MP4. Future plays can start directly with the full movie timeline.';
        note.style.cssText = 'font-size:13px;line-height:1.5;opacity:.8';
        const cancel = document.createElement('button');
        cancel.className = 'btn btn-block';
        cancel.textContent = 'Cancel waiting';
        cancel.addEventListener('click', cancelPreparation);
        const stream = document.createElement('button');
        stream.className = 'btn btn-block';
        stream.style.marginTop = '8px';
        stream.textContent = 'Play now (limited native seeking)';
        stream.addEventListener('click', () => {
            state.streamNow = true;
            panel.remove();
        });
        card.append(title, status, progress, note, cancel, stream);
        panel.appendChild(card);
        document.body.appendChild(panel);
        state.panel = panel;
        state.status = status;
        state.progress = progress;
    }

    async function requestPlayback(path, at) {
        cancelPreparation();
        const state = {cancelled: false, streamNow: false, panel: null};
        Core.preparation = state;
        const capabilities = browserCapabilities();
        // Browsers with native HLS expose Apple's live controls for EVENT
        // playlists. Ask the server for a finite, range-seekable source first.
        const preferSeekable = nativeHlsSupported(document.createElement('video'));
        const start = prefer => api('/playback/start', {
            method: 'POST',
            body: JSON.stringify({
                path, capabilities, device_id: deviceId(), quality: 'auto',
                position: Math.max(0, Number(at) || 0), prefer_seekable: prefer,
            }),
        });
        try {
            await retirement;
            if (state.cancelled) return null;
            let result = await start(preferSeekable);
            if (result?.preparation && !state.cancelled) {
                preparationPanel(state);
                const id = result.preparation.id;
                if (!id) throw new Error('Server did not return a preparation job');
                for (;;) {
                    if (state.cancelled) return null;
                    if (state.streamNow) {
                        result = await start(false);
                        break;
                    }
                    const data = await api('/playback/offline/' + encodeURIComponent(id));
                    const job = data?.job;
                    if (!job) throw new Error('Preparation job not found');
                    const pct = Math.min(100, Math.max(0, Number(job.progress || 0)));
                    state.progress.value = pct;
                    state.status.textContent = pct >= 99
                        ? 'Finalising MP4 index…'
                        : 'Preparing video: ' + Math.round(pct) + '%';
                    if (['failed', 'cancelled', 'deleted'].includes(job.status)) {
                        throw new Error(job.error || 'Video preparation ' + job.status);
                    }
                    if (job.status === 'ready' && job.ready) {
                        result = await start(true);
                        if (result?.preparation) throw new Error('Prepared file changed; open the movie again');
                        break;
                    }
                    await new Promise(resolve => setTimeout(resolve, 1000));
                }
            }
            if (state.cancelled || Core.preparation !== state) {
                retireSession(result?.session?.id);
                return null;
            }
            return result;
        } finally {
            state.panel?.remove();
            if (Core.preparation === state) Core.preparation = null;
        }
    }

    playVideo = async function nomadPlayVideo(path, at = 0) {
        const mediaKind = kindOf(path);
        if (mediaKind !== 'video') return legacyPlayVideo(path, at);

        let startedId = null;
        try {
            if (Core.current) stopVideo();
            const result = await requestPlayback(path, at);
            if (!result) return;
            startedId = result.session.id;

            console.info('[Nomad playback plan]', {
                path,
                mode: result.plan?.mode,
                source: result.plan?.source,
                target: result.plan?.target,
                reasons: result.plan?.reasons || [],
            });

            const isHls = result.playback?.type === 'hls';
            const finite = result.playback?.finite === true;
            const legacyStart = isHls && !finite ? 0 : Math.max(0, Number(result.session?.position ?? at) || 0);
            runLegacyPlayer(path, result.playback.url, legacyStart);

            const sourceDuration = Number(result.session?.duration || result.plan?.source?.duration || 0);
            const current = {
                id: result.session.id,
                path,
                type: result.playback.type,
                mode: result.plan?.mode,
                quality: result.session?.quality || 'auto',
                url: result.playback.url,
                finite,
                offset: isHls && !finite ? Math.max(0, Number(result.session?.position ?? at) || 0) : 0,
                audioTrack: result.session?.audio_track ?? null,
                subtitleTrack: result.session?.subtitle_track ?? null,
                sourceDuration: sourceDuration > 0 && isFinite(sourceDuration) ? sourceDuration : 0,
                hls: null,
                heartbeatTimer: null,
            };
            Core.current = current;
            syncRange();
            V.nomadPlaybackSession = current.id;
            V.nomadOffset = current.offset;

            if (isHls) {
                let modeLabel = String(current.mode || '').replaceAll('_', ' ');
                if (current.mode === 'transcode_audio') {
                    modeLabel = 'Audio fallback — video copied, audio converted to AAC';
                } else if (current.mode === 'remux') {
                    modeLabel = 'Container fallback — video/audio copied';
                } else if (current.mode === 'transcode_video') {
                    modeLabel = 'Video conversion fallback';
                }
                toast(`${modeLabel || 'Optimized'} playback`, 'info', 2400);
                await attachHls(current, true);
                if (current.finite && legacyStart > 0 && V?.el) {
                    const video = V.el;
                    const resume = () => {
                        if (Core.current === current) video.currentTime = legacyStart;
                    };
                    if (video.readyState >= 1) resume();
                    else video.addEventListener('loadedmetadata',resume,{once:true});
                }
            }
            if (!isHls && result.session?.metadata?.native_copy_id) {
                $('#player-sub').textContent = 'MP4 · Full timeline';
            }
            startHeartbeat(current);
        } catch (err) {
            console.warn('[Nomad playback core] optimized playback failed:', err);
            if (startedId) {
                if (Core.current?.id === startedId) stopVideo();
                else retireSession(startedId);
            }
            if (storageIoFailure(err)) {
                toast('Storage read failed — the media drive disconnected or returned an I/O error. Playback stopped instead of retrying the drive.', 'error', 10000);
                return;
            }
            toast(`Optimized playback unavailable: ${err?.message || err}`, 'error', 8000);
            if (legacyRawFallbackAllowed(path)) {
                legacyPlayVideo(path, at);
            }
        }
    };

    stopVideo = function nomadStopVideo() {
        cancelPreparation();
        const retiring = Core.current;
        finishDrag(false);
        Core.touchScrubbing = false;
        if (retiring) {
            retiring.closing = true;
            stopHeartbeat(retiring);
            destroyHls(retiring);
        }
        legacyStopVideo();
        Core.current = null;
        syncRange();
        retireSession(retiring?.id);
    };

    if (typeof showScreen === 'function') {
        const previousShowScreen = showScreen;
        showScreen = function(name) {
            if (name !== 'player' && (Core.current || Core.preparation)) stopVideo();
            return previousShowScreen(name);
        };
    }
    window.addEventListener('pagehide', () => {
        if (Core.current || Core.preparation) stopVideo();
    });

    if (legacyReconnectVideo) {
        reconnectVideo = function nomadReconnectVideo() {
            const current = Core.current;
            if (current?.hls) {
                try { current.hls.startLoad(); } catch {}
                return;
            }
            return legacyReconnectVideo();
        };
    }

    if (legacyUpdateScrub) {
        updateScrub = function nomadUpdateScrub() {
            if (Core.touchScrubbing || Core.seeking) return;
            const current = Core.current;
            const v = V?.el;
            const total = absoluteDuration();
            if (!current || current.type !== 'hls' || !v || total <= 0) {
                const result = legacyUpdateScrub();
                syncRange();
                return result;
            }
            const elapsed = absolutePosition();
            const pct = Math.max(0, Math.min(100, (elapsed / total) * 100));
            $('#player-fill').style.width = `${pct}%`;
            $('#player-knob').style.left = `${pct}%`;
            $('#player-elapsed').textContent = fmtTime(elapsed);
            $('#player-remaining').textContent = `-${fmtTime(Math.max(0, total - elapsed))}`;
            syncRange();
        };
    }

    if (legacySaveProgress) {
        saveProgress = async function nomadSaveProgress(finished = false) {
            const current = Core.current;
            const v = V?.el;
            const duration = absoluteDuration();
            if (!current || current.type !== 'hls' || !v || !V.path || duration <= 0) {
                return legacySaveProgress(finished);
            }
            const currentTime = finished ? duration : absolutePosition();
            try {
                await fetch(`${API}/media/progress`, {
                    method: 'POST',
                    headers: { ...authHeaders(), 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path: V.path, current_time: currentTime, duration }),
                    keepalive: true,
                });
            } catch {}
        };
    }

    async function replacementSeek(current, target, wasPlaying) {
        const oldId = current.id;
        const result = await api('/playback/start', {
            method: 'POST',
            body: JSON.stringify({
                path: current.path,
                capabilities: browserCapabilities(),
                device_id: deviceId(),
                quality: current.quality || 'auto',
                position: Math.max(0, Number(target) || 0),
                audio_track: current.audioTrack ?? null,
                subtitle_track: current.subtitleTrack ?? null,
            }),
        });
        const newId = result.session?.id;
        if (!newId || result.playback?.type !== 'hls') {
            if (newId) retireSession(newId);
            throw new Error('Replacement HLS session was not created');
        }
        if (Core.current !== current) {
            retireSession(newId);
            return;
        }

        current.id = newId;
        current.type = result.playback.type;
        current.mode = result.plan?.mode || current.mode;
        current.quality = result.session?.quality || current.quality || 'auto';
        current.url = result.playback.url;
        current.offset = Math.max(0, Number(result.session?.position ?? target) || 0);
        const duration = Number(result.session?.duration || result.plan?.source?.duration || 0);
        if (duration > 0 && isFinite(duration)) current.sourceDuration = duration;
        V.url = current.url;
        V.nomadPlaybackSession = current.id;
        V.nomadOffset = current.offset;

        await attachHls(current, wasPlaying);
        retireSession(oldId);
        updateScrub();
        heartbeat(wasPlaying ? 'playing' : 'paused');
    }

    async function seekHls(target) {
        const current = Core.current;
        const video = V?.el;
        if (!current || current.type !== 'hls' || !video || Core.seeking) return;
        Core.seeking = true;
        const wasPlaying = !video.paused;
        try {
            // Cheap stream-copy jobs are safe to overlap briefly. Prepare the
            // target in a fresh session while the current stream is still
            // available, then retire the old FFmpeg job after handover. This
            // avoids same-session terminate/restart races and preserves playback
            // if preparing the seek target fails.
            if ((current.mode === 'remux' || current.mode === 'transcode_audio')
                && current.audioTrack == null && current.subtitleTrack == null
                && ['auto', 'original'].includes(current.quality || 'auto')) {
                await replacementSeek(current, target, wasPlaying);
                return;
            }

            const result = await api(`/playback/sessions/${encodeURIComponent(current.id)}/seek`, {
                method: 'POST',
                body: JSON.stringify({ position: Math.max(0, Number(target) || 0) }),
            });
            if (Core.current !== current || current.closing) {
                retireSession(result.session?.id);
                return;
            }
            current.offset = Number(result.source_offset || 0);
            const duration = Number(result.session?.duration || 0);
            if (duration > 0 && isFinite(duration)) current.sourceDuration = duration;
            current.url = result.playback.url;
            V.url = current.url;
            V.nomadOffset = current.offset;
            await attachHls(current, wasPlaying);
            updateScrub();
            heartbeat(wasPlaying ? 'playing' : 'paused');
        } catch (err) {
            toast(`Could not seek: ${err?.message || err}`, 'error', 7000);
        } finally {
            Core.seeking = false;
            updateScrub();
        }
    }

    const scrubber = $('#player-scrubber');
    let range = null;
    let drag = null;

    function canSeek() {
        return Boolean(Core.current && V?.el && absoluteDuration() > 0);
    }

    function boundedTarget(target) {
        return Math.max(0, Math.min(Math.max(0, absoluteDuration() - 0.5), target));
    }

    function previewSeek(target) {
        const total = absoluteDuration();
        if (!total || target == null) return;
        const pct = target / total * 100;
        $('#player-fill').style.width = pct + '%';
        $('#player-knob').style.left = pct + '%';
        $('#player-elapsed').textContent = fmtTime(target);
        $('#player-remaining').textContent = '-' + fmtTime(Math.max(0, total - target));
        if (range) range.setAttribute('aria-valuetext', fmtTime(target) + ' of ' + fmtTime(total));
    }

    function syncRange() {
        if (!range || drag || Core.seeking) return;
        const total = absoluteDuration();
        range.disabled = !canSeek();
        range.max = String(total > 0 ? total : 1);
        range.value = String(Math.min(total || 0, absolutePosition()));
        if (total > 0) range.setAttribute('aria-valuetext',
            fmtTime(Number(range.value)) + ' of ' + fmtTime(total));
    }

    function seekAbsolute(target) {
        if (!canSeek() || Core.seeking || !Number.isFinite(target)) return;
        target = boundedTarget(target);
        if (Core.current.type === 'hls' && !Core.current.finite) return seekHls(target);
        V.el.currentTime = target;
        updateScrub();
    }

    function finishDrag(commit) {
        const done = drag;
        if (!done) return;
        drag = null;
        Core.touchScrubbing = false;
        $('#screen-player')?.classList.remove('nomad-scrubbing');
        if (typeof showChrome === 'function') showChrome();
        if (commit && done.changed && Core.current === done.current
                && Core.current.id === done.id && V?.el === done.video) {
            seekAbsolute(Number(range.value));
        }
        updateScrub();
        syncRange();
    }

    if (scrubber) {
        const track = scrubber.querySelector('.scrub-track');
        if (track) {
            // The browser owns the actual thumb and drag gesture. Keep the
            // legacy display nodes for existing player code, but hide them.
            range = document.createElement('input');
            range.type = 'range';
            range.id = 'nomad-video-seek';
            range.min = '0';
            range.max = '1';
            range.step = '0.1';
            range.value = '0';
            range.disabled = true;
            range.setAttribute('aria-label', 'Seek through video');
            track.hidden = true;
            track.style.display = 'none';
            track.insertAdjacentElement('afterend', range);

            const style = document.createElement('style');
            style.textContent = `
                #player-scrubber { padding: 0; margin: 0; touch-action: auto; }
                #nomad-video-seek {
                    display: block; box-sizing: border-box; width: 100%;
                    height: 44px; margin: 0; padding: 0; border: 0;
                    accent-color: var(--color-accent);
                    cursor: pointer; touch-action: pan-y;
                    -webkit-user-select: none; user-select: none;
                }
                #player-scrubber .scrub-times { margin-top: 0; }
                #screen-player.nomad-scrubbing .player-controls {
                    opacity: 1 !important; transform: none !important;
                    pointer-events: auto !important;
                }
                @media (pointer: coarse) {
                    #screen-player.chrome-hidden .player-controls {
                        opacity: 1; transform: none; pointer-events: auto;
                    }
                }
            `;
            document.head.appendChild(style);

            const begin = () => {
                if (drag || !canSeek() || Core.seeking) return;
                drag = { current: Core.current, id: Core.current.id,
                         video: V.el, changed: false };
                Core.touchScrubbing = true;
                $('#screen-player')?.classList.add('nomad-scrubbing');
                if (typeof releaseChrome === 'function') releaseChrome();
            };
            // Do not cancel default pointer/touch events: Safari needs them
            // to move the native range thumb. Input previews; change commits.
            range.addEventListener('pointerdown', begin);
            range.addEventListener('touchstart', begin, { passive: true });
            range.addEventListener('input', () => {
                begin();
                if (!drag) return;
                drag.changed = true;
                previewSeek(Number(range.value));
            });
            range.addEventListener('change', () => {
                begin();
                if (drag) drag.changed = true;
                finishDrag(true);
            });
            // Some browser versions emit change only after pointerup.
            // Let that event run first; finish once if it is not emitted.
            const end = () => {
                const pending = drag;
                if (pending) setTimeout(() => {
                    if (drag === pending) finishDrag(true);
                }, 0);
            };
            window.addEventListener('pointerup', end, true);
            window.addEventListener('touchend', end, { capture: true, passive: true });
            // iOS may cancel a pointer sequence when its native range control
            // takes ownership of the touch. Do not reset the thumb mid-drag.
            window.addEventListener('pointercancel', event => {
                if (event.pointerType !== 'touch') finishDrag(false);
            }, true);
            window.addEventListener('touchcancel', () => finishDrag(false), true);
            range.addEventListener('blur', () => finishDrag(true));
            // The legacy scrubber is a bubbling click handler; keep it from
            // issuing a second seek, without preventing native range behavior.
            range.addEventListener('click', event => event.stopPropagation());
            scrubber.addEventListener('click', event => {
                if (event.target === range) return;
                event.stopImmediatePropagation();
            }, true);
            syncRange();
        }
    }

    // Capture before the legacy controls, which only know the current HLS window.
    for (const [selector, delta] of [['#player-back15', -15], ['#player-fwd30', 30]]) {
        $(selector)?.addEventListener('click', event => {
            if (!canSeek()) return;
            event.preventDefault();
            event.stopImmediatePropagation();
            seekAbsolute(absolutePosition() + delta);
        }, true);
    }

    // An explicit, reusable prepared MP4 gives native iOS a real VOD timeline.
    // The normal fast HLS path stays available throughout preparation.
    const full = $('#player-full');
    if (full?.parentElement) {
        const button = document.createElement('button');
        button.className = 'btn';
        button.type = 'button';
        button.textContent = 'Full timeline';
        button.title = 'Prepare a seekable MP4 for native fullscreen (uses disk space)';
        full.parentElement.insertBefore(button, full);
        let preparing = false;
        button.addEventListener('click', async () => {
            const current = Core.current;
            const video = V?.el;
            if (preparing || Core.seeking || !current || !video) return;
            if (current.type === 'direct') {
                toast('This video already has a full native timeline.', 'info', 3000);
                return;
            }
            const id = current.id;
            const stillCurrent = () => Core.current === current && current.id === id;
            const endpoint = '/playback/sessions/' + encodeURIComponent(id) + '/native-timeline';
            const request = () => api(endpoint, {
                method: 'POST',
                body: JSON.stringify({ path: current.path, position: absolutePosition() }),
            });
            preparing = true;
            button.disabled = true;
            button.textContent = 'Preparing…';
            try {
                let result = await request();
                if (!result.playback) {
                    toast('Preparing a seekable MP4. You can keep watching; the prepared copy is reusable.', 'info', 6000);
                    const jobId = result.job?.id;
                    if (!jobId) throw new Error('Preparation did not return a job');
                    while (stillCurrent()) {
                        await new Promise(resolve => setTimeout(resolve, 2000));
                        if (!stillCurrent()) return;
                        const status = await api('/playback/offline/' + encodeURIComponent(jobId));
                        const job = status.job;
                        if (!job) throw new Error('Preparation job not found');
                        button.textContent = Math.round(Number(job.progress || 0)) + '%';
                        if (['failed', 'cancelled', 'deleted'].includes(job.status)) {
                            throw new Error(job.error || 'Preparation ' + job.status);
                        }
                        if (job.status === 'ready' && job.ready) {
                            result = await request();
                            break;
                        }
                    }
                }
                if (!stillCurrent()) {
                    if (result.playback && result.session?.id) retireSession(result.session.id);
                    return;
                }
                if (!result.playback) throw new Error('Prepared video is not ready');
                const absolute = absolutePosition();
                const wasPlaying = !video.paused;
                Core.seeking = true;
                const old = { ...current };
                try {
                    await Core.applyReplacement(result, { absolute, autoplay: wasPlaying });
                } catch (err) {
                    retireSession(result.session.id);
                    if (Core.current === current && current.id === result.session.id) {
                        Object.assign(current, old);
                        current.hls = null;
                        V.url = old.url;
                        V.nomadPlaybackSession = old.id;
                        V.nomadOffset = old.offset;
                        await attachHls(current, wasPlaying);
                    }
                    throw err;
                } finally {
                    Core.seeking = false;
                    updateScrub();
                }
                retireSession(id);
                toast('Full native timeline ready. Open fullscreen to seek anywhere.', 'success', 5000);
            } catch (err) {
                toast(err?.message || 'Could not prepare full timeline', 'error', 7000);
            } finally {
                preparing = false;
                button.disabled = false;
                button.textContent = 'Full timeline';
            }
        });
    }

})();
