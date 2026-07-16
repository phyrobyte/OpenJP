export function destroyHls(instance) {
  if (instance) instance.destroy();
  return null;
}

export function attachHls(player, url, onFatal) {
  if (player.canPlayType('application/vnd.apple.mpegurl')) {
    player.src = url;
    player.load();
    return null;
  }
  if (!window.Hls?.isSupported()) {
    onFatal('This browser has neither native HLS nor MediaSource playback.');
    return null;
  }
  const hls = new window.Hls({
    enableWorker: true,
    backBufferLength: 60,
    maxBufferLength: 90,
    startFragPrefetch: true,
  });
  hls.on(window.Hls.Events.ERROR, (_event, data) => {
    if (!data.fatal) return;
    if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR) hls.startLoad();
    else if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
    else onFatal(`HLS playback failed: ${data.details || 'unknown error'}`);
  });
  hls.loadSource(url);
  hls.attachMedia(player);
  return hls;
}

