import Hls from "hls.js";

/** Attach an HLS (m3u8) or plain mp4 source to a <video>. Returns a cleanup fn. */
export function attachHls(video: HTMLVideoElement, src: string): () => void {
	if (!src) return () => {};
	if (src.includes(".m3u8") && Hls.isSupported()) {
		const hls = new Hls({ enableWorker: true });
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
