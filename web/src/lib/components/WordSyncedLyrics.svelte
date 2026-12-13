<script module lang="ts">
	const AM_LYRICS_CDN_URL =
		"https://cdn.jsdelivr.net/npm/@uimaxbai/am-lyrics/dist/src/am-lyrics.min.js";

	let cdnPromise: Promise<void> | null = null;

	function loadAmLyrics(): Promise<void> {
		if (typeof window === "undefined") return Promise.resolve();
		if (customElements.get("am-lyrics")) return Promise.resolve();
		if (cdnPromise) return cdnPromise;

		cdnPromise = new Promise<void>((resolve, reject) => {
			const whenDefined = () =>
				customElements
					.whenDefined("am-lyrics")
					.then(() => resolve(), reject);

			const script = document.createElement("script");
			script.type = "module";
			script.src = AM_LYRICS_CDN_URL;
			script.crossOrigin = "anonymous";
			script.dataset.amLyricsCdn = "true";

			script.onload = whenDefined;
			script.onerror = () => {
				cdnPromise = null;
				script.remove();
				reject(new Error("Failed to load am-lyrics from jsDelivr"));
			};

			document.head.appendChild(script);
		});

		return cdnPromise;
	}
</script>

<script lang="ts">
	import { onMount, untrack } from "svelte";

	type AmLyricsElement = HTMLElement & {
		currentTime: number;
		duration: number;
		fetchLyrics?: () => Promise<void> | void;
		updateComplete?: Promise<unknown>;
		/** Lit state, private in its typings but readable at runtime. */
		lyrics?: unknown[];
		isLoading?: boolean;
	};

	interface Props {
		title: string;
		artist: string;
		album?: string;
		durationSeconds?: number;
		currentTimeSeconds?: number;
		isPlaying?: boolean;
		active?: boolean;
		isrc?: string;
		maxFps?: number;
		onseek?: (seconds: number) => void;
		/** am-lyrics found nothing (or couldn't load): the caller falls back. */
		onunavailable?: () => void;
		/** am-lyrics settled with lyric lines on screen. */
		onavailable?: () => void;
	}


	// ---------------------------------------------------------------------------
	// Props & state
	// ---------------------------------------------------------------------------

	let {
		title,
		artist,
		album = "",
		durationSeconds = 0,
		currentTimeSeconds = 0,
		isPlaying = false,
		/** False while the panel is hidden behind the queue: stop publishing time. */
		active = true,
		isrc = "",
		maxFps = 60,
		onseek = () => {},
		onunavailable = () => {},
		onavailable = () => {},
	}: Props = $props();

	/**
	 * Nếu thời gian player báo về lệch ít hơn ngưỡng này so với clock nội bộ
	 * thì chỉ chỉnh mốc, không publish ngay → không phá giới hạn maxFps.
	 * Lệch lớn hơn (seek, tua) mới cập nhật tức thì.
	 */
	const RESYNC_THRESHOLD_MS = 300;

	let element = $state<AmLyricsElement | null>(null);
	let ready = $state(false);
	let isPhone = $state(false);
	let mountElement = $state(false);
	$effect(() => {
		// The module can finish loading behind Queue. Construct its element on reveal.
		if (ready && active) mountElement = true;
	});


	const durationMs = $derived(
		durationSeconds > 0 ? Math.round(durationSeconds * 1000) : 0,
	);
	// Rounded: the player swaps the metadata's whole seconds for the media's exact
	// float once it loads, which used to refetch (and flash) the lyrics every track.
	const songKey = $derived(
		[title, artist, album, isrc, Math.round(durationSeconds)].join("|"),
	);

	// Clock: không cần reactive, chỉ dùng nội bộ
	let clockFrame: ReturnType<typeof setInterval> | null = null;
	let anchorMediaTimeMs = 0;
	let anchorWallClockMs = 0;

	let disposed = false;

	// ---------------------------------------------------------------------------
	// Clock
	// ---------------------------------------------------------------------------

	function clampTime(ms: number): number {
		const max = durationMs > 0 ? durationMs : Infinity;
		return Math.min(Math.max(0, ms), max);
	}

	/**
	 * Gán thời gian hiện tại cho element.
	 * am-lyrics xử lý currentTime qua setter (không qua render của Lit),
	 * nên chỉ cần gán property; attribute 'current-time' không được lắng nghe.
	 */
	function publishCurrentTime(ms: number) {
		if (!element) return;
		const t = clampTime(ms);
		element.currentTime = t;
	}

	function stopClock() {
		if (clockFrame !== null) {
			clearInterval(clockFrame);
			clockFrame = null;
		}
	}

	/**
	 * Chạy bằng setInterval với nhịp `maxFps` thay vì rAF: rAF thức dậy ở mọi
	 * vsync (60–120Hz) dù chỉ publish 15 lần/giây, tốn pin trên điện thoại.
	 */
	function runClock() {
		stopClock();

		const tick = () => {
			if (!element || !isPlaying) return stopClock();
			// performance.now() có thể nhỉnh hơn mốc một chút → chặn để không chạy lùi.
			const elapsed = Math.max(0, performance.now() - anchorWallClockMs);
			publishCurrentTime(anchorMediaTimeMs + elapsed);
		};

		tick(); // frame đầu luôn được chạy
		if (!element || !isPlaying) return;
		clockFrame = setInterval(tick, 1000 / (maxFps > 0 ? maxFps : 60));
	}

	function anchorClock(mediaTimeMs: number, playing: boolean) {
		const now = performance.now();
		const target = clampTime(mediaTimeMs);

		if (document.hidden) {
			anchorMediaTimeMs = target;
			anchorWallClockMs = now;
			stopClock();
			return;
		}

		if (playing && clockFrame !== null) {
			const predicted = anchorMediaTimeMs + (now - anchorWallClockMs);
			if (Math.abs(target - predicted) < RESYNC_THRESHOLD_MS) {
				anchorMediaTimeMs = target;
				anchorWallClockMs = now;
				return;
			}
		}

		anchorMediaTimeMs = target;
		anchorWallClockMs = now;
		publishCurrentTime(target);

		if (playing) runClock();
		else stopClock();
	}

	// ---------------------------------------------------------------------------
	// Element setup
	// ---------------------------------------------------------------------------

	function setOrRemove(target: HTMLElement, name: string, value: string) {
		if (value) target.setAttribute(name, value);
		else target.removeAttribute(name);
	}

	function applyAttributes(target: AmLyricsElement) {
		target.setAttribute("song-title", title);
		target.setAttribute("song-artist", artist);
		target.setAttribute("query", `${title} ${artist}`.trim());
		setOrRemove(target, "song-album", album);
		setOrRemove(target, "isrc", isrc);
		setOrRemove(
			target,
			"song-duration",
			durationMs ? String(durationMs) : "",
		);
		target.duration = durationMs;

		target.setAttribute("autoscroll", "");
		target.setAttribute("translation-language", "vi");
	}

	function hideSourceFooter(target: AmLyricsElement) {
		const root = target.shadowRoot;
		if (!root || root.querySelector("style[data-hide-source-footer]"))
			return;

		const style = document.createElement("style");
		style.dataset.hideSourceFooter = "true";
		style.textContent = `
			.lyrics-footer .footer-content,
			.download-controls {
				display: none !important;
			}
			@media (max-width: 899px) {
				.lyrics-line,
				.lyric-line {
					font-size: 22px !important;
					font-weight: 600 !important;
				}
			}
		`;
		root.appendChild(style);
	}

	// ---------------------------------------------------------------------------
	// Lifecycle
	// ---------------------------------------------------------------------------

	onMount(() => {
		loadAmLyrics()
			.then(() => {
				if (!disposed) ready = true;
			})
			.catch((error) => {
				console.error(error);
				if (!disposed) onunavailable();
			});

		// Hiện lại → publish ngay thời gian hiện tại và chạy lại clock nếu đang phát.
		const onVisibilityChange = () => {
			if (document.hidden || !active || settledKey !== songKey) stopClock();
			else if (ready && element)
				anchorClock(Math.max(0, currentTimeSeconds) * 1000, isPlaying);
		};
		document.addEventListener("visibilitychange", onVisibilityChange);

		return () => {
			disposed = true;
			document.removeEventListener("visibilitychange", onVisibilityChange);
			stopClock();
		};
	});

	$effect(() => {
		// Phones and tablets (iPad): per-line filter: blur is re-rasterised on every
		// publish, too costly on mobile GPUs.
		const mq = window.matchMedia("(max-width: 899px), (pointer: coarse)");
		const update = () => (isPhone = mq.matches);
		update();
		mq.addEventListener("change", update);
		return () => mq.removeEventListener("change", update);
	});

	$effect(() => {
		const target = element;
		if (!target) return;
		target.toggleAttribute("no-blur", isPhone);
	});

	// Gắn listener + ẩn footer, một lần khi element sẵn sàng
	$effect(() => {
		const target = element;
		if (!ready || !target) return;

		const handleLineClick = (event: Event) => {
			const timestamp = (event as CustomEvent<{ timestamp?: number }>)
				.detail?.timestamp;
			if (typeof timestamp === "number") onseek(timestamp / 1000);
		};

		target.addEventListener("line-click", handleLineClick);
		hideSourceFooter(target);

		return () => target.removeEventListener("line-click", handleLineClick);
	});

	// Lit normally starts the fetch when song attributes change. Resume observation on
	// reveal without reapplying them or starting another request.
	let appliedKey: string | undefined;
	let checkedKey: string | undefined;
	let settledKey = $state<string>();
	$effect(() => {
		const target = element;
		if (!active || !ready || !target) return;
		const key = songKey;
		if (key === appliedKey && key === settledKey) return;
		if (key !== appliedKey) {
			appliedKey = key;
			checkedKey = undefined;
			untrack(() => applyAttributes(target));
		}

		let cancelled = false;
		let timer: ReturnType<typeof setTimeout>;
		let observer: MutationObserver | undefined;
		const pollUntil = performance.now() + 2000;
		function check() {
			if (cancelled || !target) return;
			if (!target.isLoading) {
				settledKey = key;
				if (target.lyrics?.length) onavailable();
				else onunavailable();
				return;
			}

			if (performance.now() < pollUntil) {
				timer = setTimeout(check, 250);
			} else if (!observer) {
				// Once the initial window has passed, let Lit's next render wake us.
				// A stalled request then costs no recurring timer or time updates.
				observer = new MutationObserver(check);
				observer.observe(target.shadowRoot ?? target, {
					childList: true, subtree: true, characterData: true,
				});
			}
		}

		async function observe(target: AmLyricsElement) {
			try {
				await target.updateComplete;
				if (cancelled) return;
				if (checkedKey !== key) {
					checkedKey = key;
					if (!target.isLoading && !target.lyrics?.length) await target.fetchLyrics?.();
				}
			} catch {
				// A failed request can still leave lyrics from another source on the element.
			}
			check();
		}
		void observe(target);
		return () => {
			cancelled = true;
			clearTimeout(timer);
			observer?.disconnect();
		};
	});

	// Play/pause hoặc seek/timeupdate từ player → re-anchor clock
	$effect(() => {
		if (!ready || !element) return;
		if (!active || settledKey !== songKey) {
			// Hidden: stop the interval so a hidden panel doesn't keep a 15 Hz
			// setInterval alive on the main thread.
			stopClock();
			return;
		}

		const playing = isPlaying;
		const timeMs = Math.max(0, currentTimeSeconds) * 1000;
		untrack(() => anchorClock(timeMs, playing));
	});
</script>

{#if typeof window !== "undefined"}
	<div class="word-synced-shell">
		<div class="word-synced-host" aria-label="Word-synced lyrics">
			{#if mountElement}
				<am-lyrics bind:this={element} class="word-synced-element"
					></am-lyrics>
			{:else}
				<p class="loading" role="status">Loading lyrics…</p>
			{/if}
		</div>
	</div>
{/if}

<style>
	.word-synced-shell,
	.word-synced-host {
		position: relative;
		width: 100%;
		height: 100%;
		min-height: 0;
	}

	.loading {
		padding: 24px 12px;
		color: var(--np-ink-2, currentColor);
	}

	.word-synced-host :global(.word-synced-element) {
		display: block;
		width: 100%;
		height: 100%;
		margin-top: 8px;
		color: white;
		font-family: inherit;

		--am-lyrics-inactive-scale: 0.95;
		--am-lyrics-highlight-color: #fff;
		--highlight-color: #fff;
	}
	@media (max-width: 899px) {
		.word-synced-host :global(.word-synced-element) {
			font-size: 22px;
			font-weight: 600;
		}
	}
	@media (prefers-color-scheme: light) {
		:global(.np:not(.video-on)) .word-synced-host :global(.word-synced-element) {
			color: var(--np-ink, #1d1d1f);
			--am-lyrics-highlight-color: var(--np-ink, #1d1d1f);
			--highlight-color: var(--np-ink, #1d1d1f);
		}
	}
</style>
