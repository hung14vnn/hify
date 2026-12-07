import Hls from "hls.js";

/**
 * Attach an HLS (m3u8) or plain mp4 source to a <video>. Returns a cleanup fn.
 * Cold music-video sessions hold the manifest request for up to ~25 s while the
 * server waits for ffmpeg's first segment, so the defaults (10 s timeout, one
 * retry) made hls.js give up and the user had to tap Video again.
 */
export function attachHls(
	video: HTMLVideoElement,
	src: string,
	opts: { onFatal?: () => void } = {},
): () => void {
	if (!src) return () => {};
	if (src.includes(".m3u8") && Hls.isSupported()) {
		const hls = new Hls({
			enableWorker: true,
			manifestLoadingTimeOut: 30_000,
			manifestLoadingMaxRetry: 6,
			manifestLoadingRetryDelay: 1_000,
			levelLoadingMaxRetry: 6,
			fragLoadingMaxRetry: 6,
		});
		let recoveredMedia = false;
		let retriedNetwork = false;
		hls.on(Hls.Events.ERROR, (_event, data) => {
			if (!data.fatal) return;
			if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !recoveredMedia) {
				recoveredMedia = true;
				hls.recoverMediaError();
				return;
			}
			if (data.type === Hls.ErrorTypes.NETWORK_ERROR && !retriedNetwork) {
				retriedNetwork = true;
				hls.startLoad();
				return;
			}
			opts.onFatal?.();
		});
		hls.loadSource(src);
		hls.attachMedia(video);
		return () => hls.destroy();
	}
	video.src = src;
	return () => {
		video.removeAttribute("src");
		video.load();
	};
}
