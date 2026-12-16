<script lang="ts">
	// Full-screen player modelled on iOS 18 Music: artwork-tinted gradient backdrop,
	// large art near the top that shrinks while paused, and a three-button footer
	// (lyrics · output device · queue). Lyrics/queue sit beside the art on desktop
	// and replace it on phones.
	import { onDestroy, tick } from "svelte";
	import { cubicOut } from "svelte/easing";
	import { time } from "../format";
	import { toggleKaraoke } from "../karaoke";
	import { songMenu } from "../menus";
	import type { TransitionConfig } from "svelte/transition";
	import { artSwap, fadeOnly, pop, rise, sheet, textSwap } from "../motion";
	import {
		getPlaybackQuality,
		setPlaybackQuality,
		streamMvAudioUrl,
		streamMvVideoUrl,
		type PlaybackQuality,
	} from "../api";
	import { artworkTint, softArt, type Tint } from "../palette";
	import { getPlayer } from "../player.svelte";
	import { sleepTimer } from "../sleepTimer.svelte";
	import { audioSettings } from "../playback/audioSettings.svelte";
	import { ui } from "../ui.svelte";
	import Artwork from "./Artwork.svelte";
	import ArtistLinks from "./ArtistLinks.svelte";
	import Icon from "./Icon.svelte";
	import VideoPlayer from "./VideoPlayer.svelte";
	import Lyrics from "./Lyrics.svelte";
	import MarqueeText from "./MarqueeText.svelte";
	import Queue from "./Queue.svelte";
	import Slider from "./Slider.svelte";

	const player = getPlayer();
	const song = $derived(player.current);
	const songId = $derived(song?.id);
	const nextSong = $derived(player.nextSong);
	const mix = $derived(player.transition);
	let videoMode = $state(false);
	let mvFull = $state(false);
	let mvQuality = $state(720);
	const mvAvailable = $derived(
		!!song && ["st-", "yt-", "ytv-"].some((p) => song!.id.startsWith(p)),
	);
	let mvPreparing = $state(false);
	let mvResume = $state<number | null>(null);
	let mvWasPlaying = false;
	let mvStart = $state(0);
	const mvSrc = $derived(
		(videoMode || mvPreparing) && song
			? streamMvVideoUrl(song.id, mvQuality)
			: "",
	);
	const mvAudioSrc = $derived(
		(videoMode || mvPreparing) && song
			? streamMvAudioUrl(song.id, mvQuality)
			: "",
	);

	$effect(() => {
		void songId;
		videoMode = false;
		mvFull = false;
		mvPreparing = false;
		mvResume = null;
	});
	$effect(() => {
		if (videoMode && player.playing) player.pause();
	});
	$effect(() => {
		// Lyrics are for the audio stream that video mode pauses.
		if (videoMode && ui.panel === "lyrics") ui.panel = null;
	});
	$effect(() => {
		if (mobileOpen) mvPreparing = false;
	});

	let mvVideoEl: HTMLVideoElement | undefined = $state();
	let mvAudioEl: HTMLAudioElement | undefined = $state();
	let mvPlaying = $state(false);
	let mvCur = $state(0);
	let mvDur = $state(0);
	let mvBuffering = $state(false);
	let mvVolume = $state(1);
	let mvMuted = $state(false);
	let mvPrepTimer: ReturnType<typeof setTimeout> | undefined;
	function syncMvAudio() {
		const v = mvVideoEl;
		const a = mvAudioEl;
		if (!v || !a) return;
		a.volume = mvVolume;
		a.muted = mvMuted;
		if (!videoMode || mvMuted || v.paused) {
			if (!a.paused) a.pause();
			return;
		}
		if (Math.abs(a.currentTime - v.currentTime) > 0.25) {
			a.currentTime = v.currentTime;
		}
		if (a.paused) void a.play().catch(() => {});
	}
	function toggleMvPlay() {
		if (!mvVideoEl) return;
		if (mvVideoEl.paused) {
			void mvVideoEl.play().catch(() => {});
			syncMvAudio();
		} else {
			mvVideoEl.pause();
			mvAudioEl?.pause();
		}
	}
	// Load the stream behind the artwork first; only swap to the video once it
	// can actually play, so switching never lands on a frozen/black frame.
	// The muted video play() starts inside the click so mobile browsers allow
	// playback; the synced <audio> starts once videoMode activates.
	function startMv() {
		if (videoMode || mvPreparing) return;
		mvResume = player.currentTime;
		mvPreparing = true;
		clearTimeout(mvPrepTimer);
		mvPrepTimer = setTimeout(() => (mvPreparing = false), 60_000);
		void tick().then(() => {
			if (!mvVideoEl) return;
			mvVideoEl.muted = true;
			void mvVideoEl.play().catch(() => {});
		});
	}
	function cancelMvPrep() {
		clearTimeout(mvPrepTimer);
		mvResume = null;
		mvPreparing = false;
	}
	function backToSong() {
		const wasPlaying = !!mvVideoEl && !mvVideoEl.paused;
		const t = mvVideoEl?.currentTime ?? mvCur;
		mvVideoEl?.pause();
		mvAudioEl?.pause();
		cancelMvPrep();
		videoMode = false;
		player.seek(t);
		if (wasPlaying) player.resume();
	}
	// The audio element is paused in video mode, so its `ended` never advances
	// the queue: hand the end of the video over to the player.
	function onMvEnded() {
		mvPlaying = false;
		mvAudioEl?.pause();
		cancelMvPrep();
		videoMode = false;
		player.next(true);
	}
	function onMvMetadata() {
		const el = mvVideoEl;
		if (!el) return;
		mvDur = el.duration ?? 0;
		if (mvResume != null) {
			const dur =
				Number.isFinite(el.duration) && el.duration > 0
					? el.duration
					: mvResume;
			const target = Math.max(
				0,
				Math.min(mvResume, Math.max(0, dur - 0.2)),
			);
			if (Math.abs(el.currentTime - target) > 0.5)
				el.currentTime = target;
			if (mvAudioEl && Math.abs(mvAudioEl.currentTime - target) > 0.5)
				mvAudioEl.currentTime = target;
			mvCur = target;
		}
	}
	function onMvCanPlay() {
		if (mvPreparing && !videoMode) {
			clearTimeout(mvPrepTimer);
			mvPreparing = false;
			videoMode = true;
			player.pause();
		}
		if (!videoMode) return;
		mvResume = null;
		mvBuffering = false;
		void mvVideoEl?.play().catch(() => {});
		syncMvAudio();
	}
	function openFullscreen() {
		mvStart = mvCur;
		mvWasPlaying = !!mvVideoEl && !mvVideoEl.paused;
		mvVideoEl?.pause();
		mvAudioEl?.pause();
		mvFull = true;
	}
	function closeFullscreen(t: number) {
		mvFull = false;
		if (!mvVideoEl) return;
		mvVideoEl.currentTime = t;
		if (mvAudioEl) mvAudioEl.currentTime = t;
		mvCur = t;
		if (mvWasPlaying) {
			void mvVideoEl.play().catch(() => {});
			syncMvAudio();
		}
	}
	function onSeekCommit(v: number | null) {
		if (v === null) return;
		if (videoMode) {
			if (mvVideoEl) mvVideoEl.currentTime = v;
			if (mvAudioEl) mvAudioEl.currentTime = v;
			mvCur = v;
		} else player.seek(v);
	}
	function onSeekInput(v: number | null) {
		if (v === null) {
			// Slider released: drop the preview so the clock follows playback again.
			// (Ignoring this left `scrub` pinned at the seek position forever: the bar
			// kept moving while the time labels stayed frozen there.)
			scrub = null;
			return;
		}
		if (videoMode) {
			if (mvVideoEl) mvVideoEl.currentTime = v;
			if (mvAudioEl) mvAudioEl.currentTime = v;
			mvCur = v;
		} else scrub = v;
	}
	function onPlayPause() {
		if (videoMode) toggleMvPlay();
		else player.toggle();
	}
	function onVolumeChange(v: number | null) {
		if (v === null) return;
		if (videoMode) {
			mvVolume = v;
			if (mvAudioEl) mvAudioEl.volume = v;
		} else player.setVolume(v);
	}
	function onMuteToggle() {
		if (videoMode) {
			mvMuted = !mvMuted;
			syncMvAudio();
		} else player.toggleMute();
	}
	let scrub = $state<number | null>(null);
	const shownTime = $derived(scrub ?? player.currentTime);
	// Whole seconds: the bar moves ~1px/s, so repainting on every timeupdate (~4/s) is wasted.
	const progressTime = $derived(Math.floor(player.currentTime));

	const trackDuration = $derived(player.duration || song?.duration || 0);
	// Round to whole seconds so the time strings are not re-formatted every millisecond.
	const formattedCurrentTime = $derived(time(Math.floor(shownTime)));
	const formattedRemainingTime = $derived(
		time(Math.max(0, Math.floor(trackDuration - shownTime))),
	);

	let npHeight = $state(0);
	let controlsVisible = $state(true);
	let controlsTimer: ReturnType<typeof setTimeout> | undefined;
	/** The lyrics panel only auto-hides the chrome once it actually has lyrics to show. */
	let lyricsHasContent = $state(false);
	let wakeLock: WakeLockSentinel | null = null;

	interface DisplayTrack {
		id: string;
		coverArt?: string;
		title?: string;
		artist?: string;
		album?: string;
		tint: Tint | null;
	}

	let currentDisplay = $state<DisplayTrack | null>(null);
	let incomingDisplay = $state<DisplayTrack | null>(null);
	let incomingActive = $state(false);
	let handoffId = $state<string | null>(null);
	let tint: Tint | null = $state(null);
	let nextTint: Tint | null = $state(null);

	$effect(() => {
		const art = song?.coverArt;
		let cancelled = false;
		Promise.resolve(artworkTint(art)).then((t) => {
			if (cancelled) return;
			tint = t;
			if (currentDisplay && currentDisplay.id === song?.id)
				currentDisplay.tint = t;
		});
		return () => (cancelled = true);
	});

	$effect(() => {
		const art = nextSong?.coverArt;
		let cancelled = false;
		if (!art) {
			nextTint = null;
			return;
		}
		Promise.resolve(artworkTint(art)).then((t) => {
			if (cancelled) return;
			nextTint = t;
			if (incomingDisplay && incomingDisplay.id === nextSong?.id)
				incomingDisplay.tint = t;
		});
		return () => (cancelled = true);
	});

	$effect(() => {
		const cur = song;
		if (!cur) {
			currentDisplay = null;
			incomingDisplay = null;
			return;
		}
		if (!currentDisplay || cur.id !== currentDisplay.id) {
			if (incomingDisplay && incomingDisplay.id === cur.id) {
				// Seamless handoff from the audio crossfade: keep .incoming on top
				// for a brief moment while the new .active <Artwork> and <canvas>
				// mount and decode underneath, so there is no 1-frame flash.
				handoffId = cur.id;
				currentDisplay = incomingDisplay;
				const timer = setTimeout(() => {
					if (!player.crossfading && incomingDisplay?.id === cur.id) {
						incomingDisplay = null;
						incomingActive = false;
					}
				}, 120);
				return () => clearTimeout(timer);
			} else {
				handoffId = null;
				incomingDisplay = null;
				incomingActive = false;
				currentDisplay = {
					id: cur.id,
					coverArt: cur.coverArt,
					title: cur.title,
					artist: cur.artist,
					album: cur.album,
					tint,
				};
			}
		}
	});

	$effect(() => {
		const isCf = player.crossfading;
		const nxt = player.nextSong;
		if (isCf && nxt) {
			incomingDisplay = {
				id: nxt.id,
				coverArt: nxt.coverArt,
				title: nxt.title,
				artist: nxt.artist,
				album: nxt.album,
				tint: nextTint,
			};
			requestAnimationFrame(() => {
				requestAnimationFrame(() => (incomingActive = true));
			});
		} else if (
			!isCf &&
			incomingDisplay &&
			incomingDisplay.id !== song?.id
		) {
			incomingActive = false;
			const timer = setTimeout(() => {
				if (!player.crossfading) incomingDisplay = null;
			}, 500);
			return () => clearTimeout(timer);
		}
	});

	const LOSSLESS = new Set([
		"flac",
		"alac",
		"wav",
		"aiff",
		"aif",
		"ape",
		"wv",
	]);
	const quality = $derived.by(() => {
		const s = song?.suffix?.toLowerCase();
		if (!s) return "";
		if (LOSSLESS.has(s)) return "Lossless";
		return song?.bitRate
			? `${s.toUpperCase()} · ${song.bitRate} kbps`
			: s.toUpperCase();
	});

	const qualityBadgeLabel = $derived.by(() => {
		const s = song?.suffix?.toLowerCase();
		if (!s) return "";
		if (LOSSLESS.has(s)) {
			const hiRes =
				(song?.bitDepth ?? 0) > 16 ||
				(song?.sampleRate ?? 0) > 48_000 ||
				(song?.bitRate ?? 0) > 1500;
			return hiRes ? "Hi-Res Lossless" : "Lossless";
		}
		const codec =
			s === "webm" || s === "opus"
				? "Opus"
				: s === "m4a"
					? "AAC"
					: s.toUpperCase();
		return song?.bitRate ? `${codec} · ${song.bitRate} kbps` : codec;
	});

	let showAudioSpecs = $state(false);
	let playbackQuality = $state<PlaybackQuality | null>(null);
	let qualityBusy = $state(false);
	const QUALITY_OPTIONS: {
		value: PlaybackQuality;
		label: string;
		detail: string;
	}[] = [
		{
			value: "HI_RES_LOSSLESS",
			label: "Hi-Res Lossless",
			detail: "Up to 24-bit / 192 kHz",
		},
		{
			value: "LOSSLESS",
			label: "Lossless",
			detail: "CD · 16-bit / 44.1 kHz",
		},
		{
			value: "HIGH",
			label: "High",
			detail: "AAC · Lossy",
		},
		{ value: "LOW", label: "Low", detail: "OPUS/AAC · Lossy" },
	];

	getPlaybackQuality()
		.then((value) => (playbackQuality = value))
		.catch(() => {});

	async function chooseQuality(value: PlaybackQuality) {
		if (qualityBusy || playbackQuality === value) return;
		qualityBusy = true;
		try {
			playbackQuality = await setPlaybackQuality(value);
			const label =
				QUALITY_OPTIONS.find((option) => option.value === value)
					?.label ?? value;
			ui.showToast(`Playback quality: ${label}`);
			player.reloadCurrent();
		} catch {
			ui.showToast("Couldn’t change playback quality");
		} finally {
			qualityBusy = false;
		}
	}

	const sampleRateLabel = $derived.by(() => {
		const sr = song?.sampleRate;
		return sr ? `${(sr / 1000).toFixed(1)} kHz` : "—";
	});
	const seekVal = $derived(videoMode ? Math.floor(mvCur) : progressTime);
	const seekMax = $derived(
		videoMode ? Math.max(mvDur, song?.duration ?? 0, mvCur) : trackDuration,
	);
	const curLabel = $derived(
		videoMode ? time(Math.floor(mvCur)) : formattedCurrentTime,
	);
	const remLabel = $derived(
		videoMode
			? time(Math.max(0, Math.floor(seekMax - mvCur)))
			: formattedRemainingTime,
	);
	const playIcon = $derived(
		(videoMode ? mvPlaying : player.active) ? "pause" : "play",
	);
	const busyNow = $derived(videoMode ? mvBuffering : player.buffering);
	const volVal = $derived(
		videoMode ? (mvMuted ? 0 : mvVolume) : player.muted ? 0 : player.volume,
	);
	const mutedNow = $derived(videoMode ? mvMuted : player.muted);

	const bitDepthLabel = $derived.by(() => {
		const s = song?.suffix?.toLowerCase() ?? "";
		if (!LOSSLESS.has(s)) return "—";
		if (typeof song?.bitDepth === "number" && song.bitDepth > 0)
			return `${song.bitDepth}-bit`;
		return song?.bitRate && song.bitRate > 1500 ? "24-bit" : "16-bit";
	});

	const formatLabel = $derived.by(() => {
		const s = (song?.suffix ?? "").toLowerCase();
		if (s === "webm" || s === "opus" || s === "ogg") return "Opus";
		if (s === "m4a") return "AAC";
		if (s === "mp3" || s === "mpeg") return "MP3";
		if (s === "wav") return "WAV";
		return s ? s.toUpperCase() : "N/A";
	});

	const transitionLabel = $derived.by(() => {
		if (!(player.webAudio && audioSettings.crossfade)) return "Off";
		const t = player.transition;
		const secs = t?.duration ?? player.crossfadeSeconds;
		const kind = t
			? t.autoMix
				? "Mixing"
				: "Fading"
			: audioSettings.autoMix
				? "AutoMix"
				: "Crossfade";
		return `${kind} · ${Math.round(secs)}s`;
	});

	const outputLabel = $derived(
		player.castStalled
			? "Not responding"
			: player.castState === "connected"
				? "Casting"
				: player.castState === "connecting"
					? "Connecting…"
					: "This Device",
	);

	function showControls() {
		controlsVisible = true;
		clearTimeout(controlsTimer);
		if (
			!isMobile ||
			ui.panel !== "lyrics" ||
			!lyricsHasContent ||
			!player.playing
		)
			return;
		controlsTimer = setTimeout(() => (controlsVisible = false), 5000);
	}

	function onPointerDown(e: PointerEvent) {
		if (
			e.target instanceof Element &&
			e.target.closest(".panel, .show-controls")
		)
			return;
		showControls();
	}

	async function releaseWakeLock() {
		if (!wakeLock) return;
		await wakeLock.release();
		wakeLock = null;
	}

	async function requestWakeLock() {
		const wakeLockApi = (
			navigator as Navigator & {
				wakeLock?: {
					request(type: "screen"): Promise<WakeLockSentinel>;
				};
			}
		).wakeLock;
		if (!wakeLockApi || wakeLock) return;
		try {
			wakeLock = await wakeLockApi.request("screen");
		} catch {
			// Screen wake lock is optional and may be denied by the browser.
		}
	}

	$effect(() => {
		if (ui.panel !== "lyrics") {
			clearTimeout(controlsTimer);
			lyricsHasContent = false;
			controlsVisible = true;
			void releaseWakeLock();
			return;
		}

		showControls();
		// Keep the screen on only while music is actually playing: a paused song
		// with lyrics open should let the display sleep.
		if (!player.playing) {
			void releaseWakeLock();
			return;
		}
		const onVisibilityChange = () => {
			if (document.visibilityState === "visible") void requestWakeLock();
		};
		document.addEventListener("visibilitychange", onVisibilityChange);
		void requestWakeLock();

		return () => {
			clearTimeout(controlsTimer);
			document.removeEventListener(
				"visibilitychange",
				onVisibilityChange,
			);
			void releaseWakeLock();
		};
	});

	$effect(() => {
		if (!isMobile || player.playing) {
			if (ui.panel === "lyrics") showControls();
			return;
		}

		clearTimeout(controlsTimer);
		controlsVisible = true;
	});

	// A stuck AirPlay/Cast hand-off keeps the clock running with no sound; say why.
	$effect(() => {
		if (player.castStalled)
			ui.showToast(
				"Playback device isn’t responding — tap the output button to switch back",
			);
	});

	async function pickOutput() {
		if (!(await player.pickOutput()))
			ui.showToast("No other playback devices found");
	}

	// ---- mobile panel + FLIP ---------------------------------------------------
	// Track the mobile breakpoint (matches the 900px CSS media query).
	const mobileQuery =
		typeof window === "undefined" ? null : window.matchMedia("(max-width: 899px)");
	let isMobile = $state(mobileQuery?.matches ?? false);
	const reducedMotionQuery =
		typeof window === "undefined"
			? null
			: window.matchMedia("(prefers-reduced-motion: reduce)");
	// Keep visited layers mounted for the crossfade until the panel closes.
	let panelReady = $state<Record<Panel, boolean>>({
		lyrics: false,
		queue: false,
	});
	type Panel = "lyrics" | "queue";
	const PANELS: Panel[] = ["lyrics", "queue"];
	// Desktop keeps the visited lyrics for this song while Queue is in front.
	let desktopLyricsId = $state<string>();
	$effect(() => {
		if (isMobile || !ui.panel) desktopLyricsId = undefined;
		else if (ui.panel === "lyrics") desktopLyricsId = player.lyricsSong?.id;
		else if (desktopLyricsId !== player.lyricsSong?.id) desktopLyricsId = undefined;
	});
	// Single source of truth: is a panel open on mobile?
	const mobileOpen = $derived(isMobile && !!ui.panel);

	let mainEl = $state<HTMLDivElement | null>(null);
	let panelEl = $state<HTMLDivElement | null>(null);
	let leaveBox: {
		top: number;
		left: number;
		width: number;
		height: number;
	} | null = null;

	$effect(() => {
		const panel = ui.panel;
		if (!panelEl) {
			panelReady.lyrics = false;
			panelReady.queue = false;
			return;
		}
		if (!panel || !isMobile || panelReady[panel]) return;

		// Give the shell one frame to paint before mounting the selected view.
		let frame = requestAnimationFrame(() => {
			frame = requestAnimationFrame(() => (panelReady[panel] = true));
		});
		return () => cancelAnimationFrame(frame);
	});

	$effect(() => {
		if (!mobileQuery) return;
		const update = () => (isMobile = mobileQuery.matches);
		update();
		mobileQuery.addEventListener("change", update);
		return () => mobileQuery.removeEventListener("change", update);
	});

	// Panel only uses opacity + transform, never touches layout.
	function panelIn(_node: HTMLElement, { duration = 500 } = {}) {
		if (reducedMotionQuery?.matches) return { duration: 0 };
		return {
			duration,
			easing: cubicOut,
			css: (t: number) =>
				`opacity:${t};transform:translateY(${(1 - t) * 16}px)`,
		};
	}

	// On leave: pull the panel out of the flow (absolute, keeping its old box) so the
	// new layout applies immediately and FLIP can animate the rest.
	function panelOut(node: HTMLElement, { duration = 350 } = {}) {
		if (reducedMotionQuery?.matches) return { duration: 0 };
		const comp = getComputedStyle(node);
		const mask =
			comp.maskImage ||
			comp.webkitMaskImage ||
			"linear-gradient(to bottom, #000 0%, #000 calc(100% - 200px), transparent calc(100% - 178px), transparent 100%)";
		if (leaveBox) {
			Object.assign(node.style, {
				position: "absolute",
				top: `${leaveBox.top}px`,
				left: `${leaveBox.left}px`,
				width: `${leaveBox.width}px`,
				height: `${leaveBox.height}px`,
				margin: "0",
				pointerEvents: "none",
				zIndex: "0",
				maskImage: mask,
				webkitMaskImage: mask,
			});
		}
		return {
			duration,
			easing: cubicOut,
			css: (t: number) =>
				`opacity:${t};transform:translateY(${(1 - t) * 14}px)`,
		};
	}

	const FLIP_EASING = "cubic-bezier(0.22, 1.08, 0.36, 1)";
	const FLIP_MS_OPEN = 550;

	async function flip(mutate: () => void) {
		if (!mainEl || reducedMotionQuery?.matches) return mutate();

		const els = () =>
			Array.from(mainEl!.querySelectorAll<HTMLElement>("[data-flip]"));

		// FIRST: measure (works even if a previous animation is mid-flight).
		const first = new Map(
			els().map((el) => [el.dataset.flip!, el.getBoundingClientRect()]),
		);
		const m = mainEl.getBoundingClientRect();
		const p = panelEl?.getBoundingClientRect();
		leaveBox = p
			? {
					top: p.top - m.top,
					left: p.left - m.left,
					width: p.width,
					height: p.height,
				}
			: null;

		mutate();
		await tick();
		leaveBox = null;

		// Cancel old animations before measuring LAST so we get the true final position.
		const rows = els();
		rows.forEach((el) => el.getAnimations().forEach((a) => a.cancel()));

		const last = rows.map((el) => ({
			el,
			before: first.get(el.dataset.flip!),
			after: el.getBoundingClientRect(),
		}));
		for (const { el, before, after } of last) {
			if (!before) continue;
			const dx = before.left - after.left;
			const dy = before.top - after.top;
			const sx = after.width ? before.width / after.width : 1;
			const sy = after.height ? before.height / after.height : 1;
			if (
				Math.abs(dx) < 0.5 &&
				Math.abs(dy) < 0.5 &&
				Math.abs(sx - 1) < 0.005 &&
				Math.abs(sy - 1) < 0.005
			)
				continue;

			el.animate(
				[
					{
						transform: `translate3d(${dx}px, ${dy}px, 0) scale(${sx}, ${sy})`,
					},
					{ transform: "translate3d(0, 0, 0) scale(1, 1)" },
				],
				{ duration: FLIP_MS_OPEN, easing: FLIP_EASING },
			);
		}
	}

	function toggleMobilePanel(panel: Panel) {
		if (isMobile && (!ui.panel || ui.panel === panel)) {
			void flip(() => ui.togglePanel(panel));
		} else {
			ui.togglePanel(panel);
		}
	}

	// Swipe-down-to-dismiss & edge-swipe-back-to-dismiss with morph transition.
	let startX = 0;
	let startY = 0;
	let dragY = $state(0);
	let edgeDrag = 0;
	let isEdgeSwipe = false;
	let dismissGesture = false;
	const EDGE_SWIPE_PX = 28;

	/**
	 * Non-passive touchstart on the sheet so edge swipes (e.g. iOS Safari back)
	 * can be intercepted before the browser starts its default horizontal slide.
	 */
	function edgeSwipeGuard(node: HTMLElement) {
		const guard = (e: TouchEvent) => {
			if (e.touches.length !== 1) return;
			const x = e.touches[0].clientX;
			if (x < EDGE_SWIPE_PX || x > window.innerWidth - EDGE_SWIPE_PX) {
				e.preventDefault();
			}
		};
		node.addEventListener("touchstart", guard, { passive: false });
		return {
			destroy: () => node.removeEventListener("touchstart", guard),
		};
	}

	function onTouchStart(e: TouchEvent) {
		if (e.touches.length !== 1) return;
		startX = e.touches[0].clientX;
		startY = e.touches[0].clientY;
		edgeDrag = 0;
		pendingDragY = 0;
		isEdgeSwipe =
			startX < EDGE_SWIPE_PX ||
			startX > window.innerWidth - EDGE_SWIPE_PX;
		// Queue/Lyrics own their touch gestures. Do not let a scroll that bubbles
		// from the panel move or dismiss the Now Playing sheet.
		dismissGesture =
			!isEdgeSwipe &&
			!(
				e.target instanceof Element &&
				e.target.closest(".panel, .slider")
			);
	}

	// touchmove fires at the display refresh rate (up to 120 Hz). Writing an inline
	// transform + toggling `transition` on the full-screen root every event forces
	// a style recalc of the whole sheet. Publish at most once per frame instead.
	let pendingDragY = 0;
	let dragFrame = 0;

	function onTouchMove(e: TouchEvent) {
		if (isEdgeSwipe) {
			const dx = e.touches[0].clientX - startX;
			edgeDrag =
				startX < EDGE_SWIPE_PX ? Math.max(0, dx) : Math.max(0, -dx);
			return;
		}
		if (!dismissGesture) return;
		pendingDragY = Math.max(0, e.touches[0].clientY - startY);
		if (dragFrame) return;
		dragFrame = requestAnimationFrame(() => {
			dragFrame = 0;
			dragY = pendingDragY;
		});
	}

	function flushDrag() {
		if (dragFrame) {
			cancelAnimationFrame(dragFrame);
			dragFrame = 0;
		}
		dragY = pendingDragY;
	}

	function onTouchEnd() {
		if (isEdgeSwipe) {
			if (edgeDrag > 60) close();
			isEdgeSwipe = false;
			edgeDrag = 0;
			return;
		}
		if (dismissGesture) {
			flushDrag();
			dragY > 110 ? close() : (dragY = 0);
		}
		pendingDragY = 0;
		dismissGesture = false;
	}

	onDestroy(() => {
		if (dragFrame) cancelAnimationFrame(dragFrame);
	});

	function close() {
		// The mini player is audio-only: keep playback going from the video's position.
		if (videoMode) backToSong();
		else if (mvPreparing) cancelMvPrep();
		ui.closeNowPlaying();
	}

	// ---- open/close morph ------------------------------------------------------
	// On phones the sheet grows out of the floating mini player and shrinks back
	// into it: the visible area is clipped from the mini pill's box to the full
	// screen, while the artwork, title/artist and play/next buttons fly between
	// their mini and full positions, and everything else fades in on top.
	// Desktop (no mini player) keeps the slide-up sheet. It all runs through the
	// Web Animations API, mostly transform/opacity (compositor) plus the one
	// clip-path, so a busy main thread while the sheet mounts can't stall it.
	// The curve is gentler than the dock's so the pill visibly grows instead of
	// jumping most of the way in the first frames.
	const MORPH_EASE = "cubic-bezier(0.24, 1.06, 0.38, 1)";
	// Title/artist are not in this list: they fly from the mini player instead.
	const MORPH_FADE =
		".grab, .art-chrome, .info .round, .progress, .transport .skip:first-child, .volume, .bottom, .panel, .nothing, .art-row.mini .meta-btn";
	// Mini player text → its Now Playing counterpart (full layout, or compact
	// row when a panel is open on mobile).
	// Mini player buttons → their Now Playing counterparts.
	const MORPH_BUTTONS = [
		{ from: "[data-np-play]", to: ".transport .pp" },
		{ from: "[data-np-next]", to: ".transport .skip:last-child" },
	];
	const MORPH_TEXT = [
		{ from: "[data-np-title]", to: ".info .title, .art-row.mini .c-title" },
		{
			from: "[data-np-artist]",
			to: ".info .artist, .art-row.mini .c-artist",
		},
	];
	let morphAnims: Animation[] = [];
	let morphStyles: { el: HTMLElement; property: string; value: string }[] = [];

	function clearMorph() {
		for (const anim of morphAnims) anim.cancel();
		for (const { el, property } of morphStyles) el.style.removeProperty(property);
		morphAnims = [];
		morphStyles = [];
	}

	/** Direction the current animations' keyframes were built for. */
	let morphBuiltFor: "in" | "out" = "in";
	/** Direction the sheet is heading now (changes when reversed mid-flight). */
	let morphDir: "in" | "out" = "in";

	// Returns a deferred config: Svelte calls it on every start *and* reversal with
	// the current direction, so open↔close interruptions can be handled here.
	function morph(node: HTMLElement) {
		// (Svelte's types declare no argument, but the runtime passes `{ direction }`.)
		return (opts?: { direction?: "in" | "out" }): TransitionConfig => {
			const dir = opts?.direction === "out" ? "out" : "in";
			const duration = dir === "out" ? 480 : 620;
			morphDir = dir;
			// The outward morph must not keep the tinted sheet over the pill: switch
			// the sheet to the mini player's default colour from its first frame.
			node.classList.toggle("closing", dir === "out");
			if (reducedMotionQuery?.matches) {
				clearMorph();
				return { duration: 0 };
			}

			// Reversed mid-flight: turn the running animations around so they continue
			// from where they are and land when Svelte's (shortened) timer does.
			if (morphAnims.some((a) => a.playState === "running")) {
				for (const a of morphAnims) {
					const own =
						Number(a.effect?.getTiming().duration) || duration;
					a.playbackRate =
						((dir === morphBuiltFor ? 1 : -1) * own) / duration;
				}
				return { duration };
			}
			clearMorph();
			morphBuiltFor = dir;

			const anchorEl =
				document.querySelector<HTMLElement>("[data-np-anchor]");
			const anchor = anchorEl?.getBoundingClientRect();
			if (!anchor?.width)
				return sheet(node, { offset: dragY });

			// Measure the whole flight before starting any effects. Starting the artwork
			// or title early would invalidate styles before the next geometry read.
			const effects: { el: Element; frames: Keyframe[] }[] = [];
			const queue = (el: Element, frames: Keyframe[]) => effects.push({ el, frames });

			// Measured against the sheet's own box so a swipe-down offset is respected.
			const box = node.getBoundingClientRect();
			const inset = [
				anchor.top - box.top,
				box.right - anchor.right,
				box.bottom - anchor.bottom,
				anchor.left - box.left,
			];

			// Artwork: transform the wrapper (origin 0 0) so the inner art lands
			// exactly on the mini player's artwork.
			const wrap = node.querySelector<HTMLElement>(".art-wrap");
			const art = wrap?.querySelector<HTMLElement>(".art");
			const fromEl = document.querySelector<HTMLElement>("[data-np-art]");
			const from = fromEl?.getBoundingClientRect();
			if (wrap && art && from?.width) {
				wrap.getAnimations().forEach((a) => a.cancel());
				const w = wrap.getBoundingClientRect();
				const b = art.getBoundingClientRect();
				const s = from.width / b.width;
				const dx = from.left - w.left - s * (b.left - w.left);
				const dy = from.top - w.top - s * (b.top - w.top);
				queue(wrap, [
					{
						offset: 0,
						transform: `translate3d(${dx}px, ${dy}px, 0) scale(${s})`,
					},
					{ offset: 1, transform: "translate3d(0, 0, 0) scale(1)" },
				]);

				// Counter the scale on the corner radius so the art smoothly
				// matches the mini player's radius (10px, or 7.5px when compact)
				// instead of snapping at the end.
				const miniArt = fromEl?.querySelector<HTMLElement>(".art");
				const miniCssRadius = miniArt
					? parseFloat(getComputedStyle(miniArt).borderRadius) || 10
					: 10;
				const miniScale =
					fromEl && fromEl.offsetWidth
						? from.width / fromEl.offsetWidth
						: 1;
				const startRadius = miniCssRadius * miniScale;
				const k = b.width / w.width;
				const layers = art.querySelector<HTMLElement>(".art-layers");
				if (layers) {
					const endRadius = parseFloat(getComputedStyle(layers).borderTopLeftRadius);
					const frames: Keyframe[] = [];
					for (let i = 0; i <= 8; i++) {
						const p = i / 8;
						const scale = s + (1 - s) * p;
						const visible =
							startRadius + (endRadius * k - startRadius) * p;
						frames.push({
							offset: p,
							clipPath: `inset(0 round ${visible / (k * scale)}px)`,
						});
					}
					queue(layers, frames);
				}
			}

			// The sheet starts as a solid copy of the mini pill (same box, radius and
			// colour) and grows to full screen; the tinted backdrop fades in over it.
			if (anchorEl) morphStyles.push({
				el: node,
				property: "background-color",
				value: getComputedStyle(anchorEl).backgroundColor,
			});
			// Title and artist: move and scale (by font size) from the mini player's
			// text onto the big text, so they read as the same line.
			// The title's flight, so a line with no visible source (the artist, hidden
			// in the compact dock) can ride along under it instead of being crossed.
			let lead: {
				dx: number;
				dy: number;
				s: number;
				box: DOMRect;
			} | null = null;
			for (const pair of MORPH_TEXT) {
				const source = document.querySelector<HTMLElement>(pair.from);
				const target = node.querySelector<HTMLElement>(pair.to);
				if (!target) continue;
				morphStyles.push({ el: target, property: "transform-origin", value: "0 0" });
				const a = source?.getBoundingClientRect();
				const visible =
					source &&
					a?.height &&
					getComputedStyle(source).opacity !== "0";
				const t = target.getBoundingClientRect();
				if (!visible) {
					if (!lead) {
						queue(target, [
							{ offset: 0, opacity: 0 },
							{ offset: 0.55, opacity: 0 },
							{ offset: 1, opacity: 1 },
						]);
						continue;
					}
					// Same transform as the title, re-based on this element's origin so
					// both move as one block (d = d_lead + (s - 1)(origin - lead origin)).
					const gx =
						lead.dx + (lead.s - 1) * (t.left - lead.box.left);
					const gy = lead.dy + (lead.s - 1) * (t.top - lead.box.top);
					queue(target, [
						{
							offset: 0,
							opacity: 0,
							transform: `translate3d(${gx}px, ${gy}px, 0) scale(${lead.s})`,
						},
						{ offset: 0.3, opacity: 0 },
						{
							offset: 1,
							opacity: 1,
							transform: "translate3d(0, 0, 0) scale(1)",
						},
					]);
					continue;
				}
				const src = getComputedStyle(source);
				const tgt = getComputedStyle(target);
				const s = parseFloat(src.fontSize) / parseFloat(tgt.fontSize);
				const dx = a.left - t.left;
				const dy = a.top + a.height / 2 - (t.top + (t.height * s) / 2);
				lead ??= { dx, dy, s, box: t };
				// Typography (weight, letter spacing): closing uses the mini's from the
				// very first frame, so the line doesn't change weight or width when the
				// real mini text takes over; opening keeps its own to avoid mid-flight reflow.
				if (dir === "out") {
					const spacing = (cs: CSSStyleDeclaration) =>
						cs.letterSpacing === "normal"
							? 0
							: parseFloat(cs.letterSpacing) || 0;
					morphStyles.push(
						{ el: target, property: "font-weight", value: src.fontWeight },
						{ el: target, property: "letter-spacing", value: `${spacing(src) / s}px` },
					);
				}
				// Animate only the transform. Let CSS handle text
				// colour so tint shades apply immediately without snapping at finish.
				queue(target, [
					{
						offset: 0,
						transform: `translate3d(${dx}px, ${dy}px, 0) scale(${s})`,
					},
					{
						offset: 1,
						transform: "translate3d(0, 0, 0) scale(1)",
					},
				]);
			}

			// Keep the sheet's top corners rounded throughout the grow. The final
			// clip must match .np too, otherwise the radius only appears after the
			// Web Animation hands control back to CSS.
			const clip = (p: number, r: number) =>
				`inset(${inset.map((v) => `${v * (1 - p)}px`).join(" ")} round ${r}px)`;
			const radius = anchor.height / 2;
			queue(node, [
				{ offset: 0, clipPath: clip(0, radius) },
				{
					offset: 0.8,
					clipPath: clip(0.8, radius),
				},
				{
					offset: 1,
					clipPath: "inset(0 round 28px 28px 0 0)",
				},
			]);

			// Play/pause and next fly onto the mini player's buttons (scaled by icon
			// size, recoloured), like the title does, so the mini's own buttons simply
			// take over when the sheet is removed. A button with no visible
			// counterpart (next, in the compact dock) just fades.
			for (const pair of MORPH_BUTTONS) {
				const target = node.querySelector<HTMLElement>(pair.to);
				if (!target) continue;
				const source = document.querySelector<HTMLElement>(pair.from);
				const a = source?.querySelector("svg")?.getBoundingClientRect();
				const b = target.querySelector("svg")?.getBoundingClientRect();
				if (
					!source ||
					!a?.width ||
					!b?.width ||
					getComputedStyle(source).opacity === "0"
				) {
					queue(target, [
						{ offset: 0, opacity: 0 },
						{ offset: 0.55, opacity: 0 },
						{ offset: 1, opacity: 1 },
					]);
					continue;
				}
				const s = a.width / b.width;
				const dx = a.left + a.width / 2 - (b.left + b.width / 2);
				const dy = a.top + a.height / 2 - (b.top + b.height / 2);
				// Scale about the icon's centre, wherever it sits in the button.
				const t = target.getBoundingClientRect();
				const origin = `${b.left + b.width / 2 - t.left}px ${b.top + b.height / 2 - t.top}px`;
				morphStyles.push({ el: target, property: "transform-origin", value: origin });
				// Transform only, so this stays a compositor animation and icons
				// keep their live CSS tint colour instead of snapping at finish.
				queue(target, [
					{
						offset: 0,
						transform: `translate3d(${dx}px, ${dy}px, 0) scale(${s})`,
					},
					{
						offset: 1,
						transform: "translate3d(0, 0, 0) scale(1)",
					},
				]);
			}

			const backdrop = node.querySelector(".backdrop");
			if (backdrop)
				queue(backdrop, [
					{ offset: 0, opacity: 0 },
					{ offset: 0.15, opacity: 0 },
					{ offset: 0.6, opacity: 1 },
					{ offset: 1, opacity: 1 },
				]);
			for (const el of node.querySelectorAll(MORPH_FADE))
				queue(el, [
					{ offset: 0, opacity: 0 },
					{ offset: 0.55, opacity: 0 },
					{ offset: 1, opacity: 1 },
				]);

			// Static values apply for the entire flight; only the changing properties
			// need animation tracks. All geometry was read against the settled layout.
			for (const { el, property, value } of morphStyles)
				el.style.setProperty(property, value);
			for (const { el, frames } of effects) {
				const keyframes = dir === "out"
					? frames.map((f) => ({ ...f, offset: 1 - (f.offset as number) })).reverse()
					: frames;
				const animation = el.animate(keyframes, {
					duration,
					easing: MORPH_EASE,
					fill: "both",
				});
				morphAnims.push(animation);
				// Panel switches can cancel child animations. The sheet owns cleanup.
				if (el === node) animation.onfinish = () => {
					if (morphDir === "in") clearMorph();
				};
			}

			// Svelte only needs the length (to keep the node mounted while closing).
			return { duration };
		};
	}

	function onKey(e: KeyboardEvent) {
		if (e.key !== "Escape") return;
		// An overlay on top (menu, pickers, removal prompt) takes this Escape (Overlays).
		// Listened to in the capture phase so this sees them before Overlays closes them.
		if (
			ui.menu ||
			ui.playlistPicker ||
			ui.sleepTimerPicker ||
			ui.removal ||
			player.karaokeWaiting
		)
			return;
		if (showAudioSpecs) showAudioSpecs = false;
		else close();
	}
</script>

<svelte:window onkeydowncapture={onKey} />

<div
	use:edgeSwipeGuard
	transition:morph
	class="np"
	class:closing={!ui.nowPlaying}
	class:dragging={dragY > 0}
	class:panel-open={mobileOpen}
	style:--np-h="{npHeight}px"
	style:--np-top={currentDisplay?.tint?.top}
	style:--np-bottom={currentDisplay?.tint?.bottom}
	style:--np-accent={currentDisplay?.tint?.accent ??
		currentDisplay?.tint?.top}
	bind:clientHeight={npHeight}
	style:transform={dragY ? `translateY(${dragY}px)` : undefined}
	style:transition={!ui.nowPlaying ? "none" : undefined}
	ontouchstart={onTouchStart}
	ontouchmove={onTouchMove}
	ontouchend={onTouchEnd}
	ontouchcancel={onTouchEnd}
	onpointerdown={onPointerDown}
	role="dialog"
	tabindex="-1"
	aria-modal="true"
	aria-label="Now Playing"
>
	<div class="backdrop" aria-hidden="true">
		{#if currentDisplay}
			{#key currentDisplay.id}
				<div
					class="backdrop-layer active"
					in:fadeOnly={{
						duration: handoffId === currentDisplay.id ? 0 : 520,
					}}
					out:fadeOnly={{
						duration: handoffId === currentDisplay.id ? 0 : 380,
					}}
				>
					<canvas
						class="backdrop-canvas"
						use:softArt={currentDisplay.coverArt}
					></canvas>
					{#if currentDisplay.tint}
						<div
							class="tint"
							style:--top={currentDisplay.tint.top}
							style:--bottom={currentDisplay.tint.bottom}
							style:--accent={currentDisplay.tint.accent ??
								currentDisplay.tint.top}
							style:--glow={currentDisplay.tint.glow ??
								"transparent"}
						>
							<div class="mesh-aura"></div>
						</div>
					{/if}
				</div>
			{/key}
		{/if}
		{#if incomingDisplay}
			<div
				class="backdrop-layer incoming"
				class:fading-in={incomingActive}
			>
				<canvas
					class="backdrop-canvas"
					use:softArt={incomingDisplay.coverArt}
				></canvas>
				{#if incomingDisplay.tint}
					<div
						class="tint"
						style:--top={incomingDisplay.tint.top}
						style:--bottom={incomingDisplay.tint.bottom}
						style:--accent={incomingDisplay.tint.accent ??
							incomingDisplay.tint.top}
						style:--glow={incomingDisplay.tint.glow ??
							"transparent"}
					>
						<div class="mesh-aura"></div>
					</div>
				{/if}
			</div>
		{/if}
	</div>

	<div class="grab" role="presentation">
		<button class="dismiss" aria-label="Close Now Playing" onclick={close}>
			<span class="pill"></span>
			<Icon name="chevronDown" size={26} />
		</button>
	</div>

	{#if showAudioSpecs && song}
		<div
			class="specs-overlay"
			onclick={() => (showAudioSpecs = false)}
			in:fadeOnly={{ duration: 180 }}
			out:fadeOnly={{ duration: 150 }}
			role="presentation"
		>
			<div
				class="specs-sheet"
				tabindex="-1"
				role="dialog"
				aria-modal="true"
				aria-label="Audio Technical Specs"
				onclick={(e) => e.stopPropagation()}
				onkeydown={(e) => {
					if (e.key === "Escape") showAudioSpecs = false;
				}}
				in:pop={{ from: 0.92, duration: 220 }}
				out:pop={{ from: 0.92, duration: 160 }}
			>
				<header class="specs-header">
					<div class="specs-title-row">
						<h3>Audio Quality</h3>
						{#if quality}
							<span class="specs-badge">{quality}</span>
						{/if}
					</div>
					<button
						class="specs-close"
						onclick={() => (showAudioSpecs = false)}
						aria-label="Close audio details"
					>
						<Icon name="close" size={14} />
					</button>
				</header>

				<section class="specs-section">
					<span class="specs-section-title">Playback Quality</span>
					<div class="specs-group quality-options">
						{#each QUALITY_OPTIONS as option (option.value)}
							<button
								class="specs-row quality-option"
								class:on={playbackQuality === option.value}
								disabled={qualityBusy}
								aria-pressed={playbackQuality === option.value}
								onclick={() => chooseQuality(option.value)}
							>
								<span class="quality-copy">
									<span class="quality-label">
										{option.label}
									</span>
									<small>{option.detail}</small>
								</span>
								{#if playbackQuality === option.value}
									<span
										class="quality-check"
										aria-hidden="true"
									>
										<Icon name="check" size={16} />
									</span>
								{/if}
							</button>
						{/each}
					</div>
				</section>

				<section class="specs-section">
					<span class="specs-section-title">Technical Details</span>
					<dl class="specs-group specs-list">
						<div class="specs-row">
							<dt>Format</dt>
							<dd class="highlight">
								{formatLabel}
							</dd>
						</div>
						<div class="specs-row">
							<dt>Bitrate</dt>
							<dd>
								{song.bitRate
									? `${song.bitRate} kbps`
									: LOSSLESS.has(
												song.suffix?.toLowerCase() ??
													"",
										  )
										? "Lossless VBR"
										: "Standard"}
							</dd>
						</div>
						<div class="specs-row">
							<dt>Sample Rate</dt>
							<dd>{sampleRateLabel}</dd>
						</div>
						<div class="specs-row">
							<dt>Bit Depth</dt>
							<dd>{bitDepthLabel}</dd>
						</div>
						<div class="specs-row">
							<dt>Audio Engine</dt>
							<dd>
								{player.webAudio
									? "Web Audio DSP"
									: "Native Audio"}{player.webAudio &&
								player.sampleRate
									? ` · ${(player.sampleRate / 1000).toFixed(1)} kHz`
									: ""}
							</dd>
						</div>
						<div class="specs-row">
							<dt>Equalizer</dt>
							<dd>
								{audioSettings.eqEnabled
									? audioSettings.preset
									: "Off"}
							</dd>
						</div>
						<div class="specs-row">
							<dt>Song Transitions</dt>
							<dd>{transitionLabel}</dd>
						</div>
						<div class="specs-row">
							<dt>Output</dt>
							<dd>{outputLabel}</dd>
						</div>
					</dl>
				</section>
			</div>
		</div>
	{/if}

	{#if song}
		{#if isMobile && ui.panel && player.playing && !controlsVisible}
			<button
				class="show-controls"
				aria-label="Show playback controls"
				onclick={showControls}
			>
				<Icon name="chevronDown" size={16} />
			</button>
		{/if}
		{#snippet panelBody(active: Panel)}
			{#each PANELS as p (p)}
				{@const on = p === active}
				{#if on || (isMobile ? panelReady[p] : p === "lyrics" && desktopLyricsId !== undefined)}
					<!-- Any touch or scroll here only brings the controls back; it is not a control itself. -->
					<div
						class="panel-view"
						class:on
						role="presentation"
						inert={on ? undefined : true}
						aria-hidden={!on}
						out:fadeOnly={{ duration: 150 }}
						onwheel={on && p === "lyrics" ? showControls : undefined}
						ontouchmove={on && p === "lyrics"
							? showControls
							: undefined}
						onpointerdown={on && p === "lyrics"
							? showControls
							: undefined}
					>
						{#if panelReady[p] || !isMobile}
							<div class="panel-fill" in:fadeOnly={{ duration: 220 }}>
								{#if p === "lyrics"}<Lyrics
										visible={on}
										onavailability={(has) =>
											(lyricsHasContent = has)}
									/>{:else}<Queue
										visible={on}
										oncontrols={(visible) =>
											(controlsVisible = visible)}
									/>{/if}
							</div>
						{/if}
					</div>
				{/if}
			{/each}
		{/snippet}

		<div class="layout" class:mobile-panel={mobileOpen}>
			<div
				class="main"
				class:panel-shift={!isMobile && !!ui.panel}
				bind:this={mainEl}
			>
				<div class="art-row" class:mini={mobileOpen}>
					<div class="art-wrap" data-flip="art">
						{#if (videoMode || mvPreparing) && mvSrc && song}
							<video
								bind:this={mvVideoEl}
								src={mvSrc}
								muted
								class="mv-video"
								class:prep={mvPreparing && !videoMode}
								playsinline
								preload="auto"
								onclick={toggleMvPlay}
								onplay={() => {
									mvPlaying = true;
									mvBuffering = false;
									if (videoMode) {
										player.pause();
										syncMvAudio();
									}
								}}
								onplaying={() => {
									mvBuffering = false;
									if (videoMode) syncMvAudio();
								}}
								onpause={() => {
									mvPlaying = false;
									mvAudioEl?.pause();
								}}
								onwaiting={() => {
									mvBuffering = true;
								}}
								ontimeupdate={() => {
									mvCur = mvVideoEl?.currentTime ?? 0;
									if (videoMode) syncMvAudio();
								}}
								onseeked={() => {
									if (videoMode && mvAudioEl && mvVideoEl)
										mvAudioEl.currentTime =
											mvVideoEl.currentTime;
								}}
								onloadedmetadata={onMvMetadata}
								ondurationchange={() =>
									(mvDur = mvVideoEl?.duration ?? 0)}
								onended={onMvEnded}
								oncanplay={onMvCanPlay}
								onerror={() => {
									if (videoMode) backToSong();
									else cancelMvPrep();
								}}
							></video>
							<audio
								bind:this={mvAudioEl}
								src={mvAudioSrc}
								preload="auto"
								onloadedmetadata={() => {
									if (
										mvVideoEl &&
										mvAudioEl &&
										Math.abs(
											mvAudioEl.currentTime -
												mvVideoEl.currentTime,
										) > 0.12
									)
										mvAudioEl.currentTime =
											mvVideoEl.currentTime;
								}}
								oncanplay={() => {
									if (videoMode) syncMvAudio();
								}}
							></audio>
							{#if videoMode}
								{#if !mvPlaying}
									<button
										class="mv-center"
										aria-label="Play"
										onclick={toggleMvPlay}
									>
										<svg
											viewBox="0 0 24 24"
											width="40"
											height="40"
											fill="#fff"
										>
											<path d="M8 5v14l11-7z" />
										</svg>
									</button>
								{/if}
								<button
									class="mv-fs"
									aria-label="Fullscreen"
									onclick={openFullscreen}
								>
									<svg
										viewBox="0 0 24 24"
										width="16"
										height="16"
										fill="none"
										stroke="currentColor"
										stroke-width="2"
										stroke-linecap="round"
										stroke-linejoin="round"
									>
										<path
											d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"
										/>
									</svg>
								</button>
								<VideoPlayer
									bind:open={mvFull}
									title={song.title}
									artist={song.artist ?? ""}
									poster={song.coverArt ?? ""}
									src={mvSrc}
									audioSrc={mvAudioSrc}
									startAt={mvStart}
									quality={mvQuality}
									qualities={[360, 720, 1080]}
									onquality={(q) => (mvQuality = q)}
									onclose={closeFullscreen}
								/>
							{/if}
						{/if}
						{#if mvAvailable && !mobileOpen}
							<div
								class="art-chrome"
								class:paused={!videoMode && !player.playing}
							>
								<div class="mv-toggle">
									<span
										class="mv-thumb"
										class:right={videoMode}
									></span>
									<button
										class:on={!videoMode}
										aria-label="Song"
										onclick={backToSong}
									>
										<svg
											viewBox="0 0 24 24"
											width="16"
											height="16"
											fill="none"
											stroke="currentColor"
											stroke-width="2"
											stroke-linecap="round"
											stroke-linejoin="round"
										>
											<path d="M9 18V5l10-2v13" /><circle
												cx="6"
												cy="18"
												r="3"
											/><circle cx="16" cy="16" r="3" />
										</svg>
									</button>
									<button
										class:on={videoMode}
										class:busy={mvPreparing}
										aria-busy={mvPreparing}
										aria-label="Video"
										onclick={startMv}
									>
										<svg
											viewBox="0 0 24 24"
											width="16"
											height="16"
											fill="none"
											stroke="currentColor"
											stroke-width="2"
											stroke-linecap="round"
											stroke-linejoin="round"
										>
											<rect
												x="3"
												y="6"
												width="13"
												height="12"
												rx="2"
											/><path d="M16 10l5-3v10l-5-3z" />
										</svg>
									</button>
								</div>
							</div>
						{/if}
						<div class="art" class:paused={!player.playing}>
							<div class="art-layers">
								{#if currentDisplay}
									{#key currentDisplay.id}
										<div
											class="art-layer active"
											in:artSwap={{
												duration:
													handoffId ===
													currentDisplay.id
														? 0
														: 420,
											}}
											out:fadeOnly={{
												duration:
													handoffId ===
													currentDisplay.id
														? 0
														: 320,
											}}
										>
											<Artwork
												id={currentDisplay.coverArt}
												size={600}
												seed={currentDisplay.album ??
													currentDisplay.title}
												priority
											/>
										</div>
									{/key}
								{/if}
								{#if incomingDisplay}
									<div
										class="art-layer incoming"
										class:fading-in={incomingActive}
									>
										<Artwork
											id={incomingDisplay.coverArt}
											size={600}
											seed={incomingDisplay.album ??
												incomingDisplay.title}
											priority
										/>
									</div>
								{/if}
							</div>
						</div>
					</div>
					<div
						class="meta"
						data-flip={mobileOpen ? "title" : undefined}
						inert={!mobileOpen ? true : undefined}
					>
						{#key song.id}
							<div
								class="compact-caption"
								in:textSwap={{ dx: 5, duration: 220 }}
							>
								<MarqueeText
									class="c-title"
									syncKey="np-title"
									active={mobileOpen && ui.nowPlaying}
									text={song.title}
								/>
								<ArtistLinks
									class="c-artist ellipsis"
									item={song}
									onclick={close}
								/>
							</div>
						{/key}
					</div>
					<button
						class="round meta-btn"
						data-flip={mobileOpen ? "star" : undefined}
						inert={!mobileOpen ? true : undefined}
						aria-label="Favorite"
						onclick={() => ui.toggleLove("song", song)}
					>
						<Icon
							name={ui.isLoved(song) ? "starFill" : "star"}
							size={16}
						/>
					</button>
					<button
						class="round meta-btn"
						data-flip={mobileOpen ? "more" : undefined}
						inert={!mobileOpen ? true : undefined}
						aria-label="More options"
						onclick={(e) => ui.openMenu(e, songMenu(song))}
					>
						<Icon name="more" size={17} />
					</button>
				</div>

				{#if mobileOpen && ui.panel}
					<div
						class="panel panel-mobile"
						bind:this={panelEl}
						in:panelIn
						out:panelOut
					>
						{@render panelBody(ui.panel)}
					</div>
				{/if}

				<div
					class="controls"
					class:panel-open={mobileOpen}
					class:overlay={mobileOpen && !!ui.panel}
					class:controls-hidden={isMobile &&
						!!ui.panel &&
						(ui.panel !== "lyrics" || lyricsHasContent) &&
						player.playing &&
						!controlsVisible}
				>
					{#if !mobileOpen}
						<div class="info">
							<div class="text-stage" data-flip="title">
								{#each [song] as track (track.id)}
									<div
										class="text"
										in:textSwap={{ dx: 7, duration: 260 }}
										out:fadeOnly={{ duration: 120 }}
									>
										<MarqueeText
											class="title"
											text={track.title}
											syncKey="np-title"
											active={ui.nowPlaying}
										/>
										<ArtistLinks
											class="artist ellipsis"
											item={track}
											onclick={close}
										/>
									</div>
								{/each}
							</div>
							<button
								class="round"
								class:on={ui.isLoved(song)}
								data-flip="star"
								aria-label="Favorite"
								aria-pressed={ui.isLoved(song)}
								onclick={() => ui.toggleLove("song", song)}
							>
								{#key ui.isLoved(song)}
									<span
										class="icon-swap"
										in:pop={{ from: 0.3, duration: 320 }}
									>
										<Icon
											name={ui.isLoved(song)
												? "starFill"
												: "star"}
											size={16}
										/>
									</span>
								{/key}
							</button>
							<button
								class="round"
								data-flip="more"
								aria-label="More options"
								onclick={(e) => ui.openMenu(e, songMenu(song))}
							>
								<Icon name="more" size={17} />
							</button>
						</div>
					{/if}

					<div class="progress" data-flip="progress">
						{#if mobileOpen && ui.panel === "lyrics"}
							<!-- Karaoke, like Apple Music Sing: right above the progress bar. -->
							<button
								class="sing-float"
								class:on={!!player.karaoke}
								aria-pressed={!!player.karaoke}
								aria-label={player.karaoke
									? "Karaoke on — back to the original"
									: "Karaoke"}
								disabled={player.karaokeLoading}
								onclick={toggleKaraoke}
							>
								{#if player.karaokeLoading}
									<span
										class="karaoke-spin"
										aria-hidden="true"
									></span>
								{:else}
									<Icon name="micSing" size={18} />
								{/if}
							</button>
						{/if}
						<Slider
							value={seekVal}
							max={seekMax}
							step={5}
							label="Seek"
							onchange={onSeekCommit}
							oninput={onSeekInput}
						/>
						<div class="times">
							<span>{curLabel}</span>
							<div class="times-center">
								{#if mutedNow}
									<!-- iOS ignores volume but honours mute, and the volume row is hidden while a panel is open. -->
									<button
										class="quality muted"
										onclick={onMuteToggle}
									>
										Muted · Tap to unmute
									</button>
								{:else if player.karaoke || player.karaokeWaiting || player.karaokeLoading}
									{#if player.karaokeLoading || player.karaokeWaiting || player.karaokePreview}
										<span
											class="fade-notice"
											in:rise={{
												distance: 5,
												duration: 260,
											}}
											out:fadeOnly={{ duration: 180 }}
										>
											<span class="fade-notice-text">
												Separating vocals
											</span>
										</span>
									{:else}
										<span
											class="quality sing-label"
											in:fadeOnly={{ duration: 200 }}
										>
											Sing
										</span>
									{/if}
								{:else if sleepTimer.isActive}
									<button
										class="quality active-timer-text"
										onclick={() =>
											(ui.sleepTimerPicker = true)}
									>
										<Icon name="clock" size={11} />
										{sleepTimer.isCountdown
											? sleepTimer.remainingLabel
											: "End of Track"}
									</button>
								{:else if mix}
									<span
										class="fade-notice"
										in:rise={{ distance: 5, duration: 260 }}
										out:fadeOnly={{ duration: 180 }}
									>
										<span class="fade-notice-text">
											{mix.autoMix ? "Mixing" : "Fading"}
										</span>
									</span>
								{:else if videoMode}
									<span
										class="quality-badge mv-quality"
										title="Music video · {mvQuality}p"
									>
										<span class="badge-text">Video</span>
									</span>
								{:else if qualityBadgeLabel}
									<button
										class="quality-badge"
										onclick={() => (showAudioSpecs = true)}
										aria-label="Audio Quality: {qualityBadgeLabel} — click for technical details"
										title="Stat for nerds"
										in:fadeOnly={{ duration: 200 }}
									>
										<span class="badge-text">
											{qualityBadgeLabel}
										</span>
									</button>
								{/if}
							</div>
							<span class="right">-{remLabel}</span>
						</div>
					</div>

					<div class="transport" data-flip="transport">
						<button
							class="skip"
							aria-label="Previous"
							onclick={() => player.previous()}
						>
							<Icon name="previous" size={36} />
						</button>
						<button
							class="pp has-ring"
							aria-label={(videoMode ? mvPlaying : player.active)
								? "Pause"
								: "Play"}
							onclick={onPlayPause}
						>
							{#key videoMode ? mvPlaying : player.active}
								<span
									class="icon-swap"
									in:pop={{ from: 0.6, duration: 220 }}
								>
									<Icon name={playIcon} size={46} />
								</span>
							{/key}
							{#if busyNow}<span class="loading-ring"></span>{/if}
						</button>
						<button
							class="skip"
							aria-label="Next"
							onclick={() => player.next()}
						>
							<Icon name="next" size={36} />
						</button>
					</div>

					{#if !mobileOpen}
						<div
							class="volume"
							data-flip="volume"
							in:fadeOnly={{ duration: 260 }}
						>
							<button
								aria-label={mutedNow ? "Unmute" : "Mute"}
								onclick={onMuteToggle}
							>
								<Icon name="speakerLow" size={15} />
							</button>
							<Slider
								value={volVal}
								max={1}
								step={0.01}
								label="Volume"
								onchange={onVolumeChange}
								oninput={(v) =>
									v !== null && player.setVolume(v)}
							/>
							<Icon name="speaker" size={17} />
						</div>
					{/if}

					<div class="bottom" data-flip="bottom">
						<button
							class="foot"
							class:on={ui.panel === "lyrics"}
							aria-label="Lyrics"
							aria-pressed={ui.panel === "lyrics"}
							disabled={videoMode}
							onclick={() => toggleMobilePanel("lyrics")}
						>
							<Icon name="lyrics" size={21} />
						</button>
						<button
							class="output"
							class:connected={player.castState === "connected"}
							class:stalled={player.castStalled}
							aria-label="Playback device: {outputLabel}"
							onclick={pickOutput}
						>
							<Icon name="airplay" size={21} />
							<span>{outputLabel}</span>
						</button>
						<button
							class="foot"
							class:on={ui.panel === "queue"}
							aria-label={player.shuffle
								? "Playing Next, shuffle on"
								: "Playing Next"}
							aria-pressed={ui.panel === "queue"}
							onclick={() => toggleMobilePanel("queue")}
						>
							<!-- Shuffle on: the shuffle variant of the icon, as Apple Music shows it. -->
							<Icon
								name={player.shuffle ? "queueShuffle" : "queue"}
								size={21}
							/>
						</button>
					</div>
				</div>
			</div>

			{#if !isMobile && ui.panel}
				<div
					class="panel panel-desktop"
					in:textSwap={{ dx: 40, duration: 420 }}
					out:textSwap={{ dx: -40, duration: 280 }}
				>
					{@render panelBody(ui.panel)}
				</div>
			{/if}
		</div>

		{#if !isMobile && ui.panel === "lyrics"}
			<button
				class="sing-corner"
				class:on={!!player.karaoke}
				aria-pressed={!!player.karaoke}
				aria-label={player.karaoke
					? "Karaoke on — back to the original"
					: "Karaoke"}
				title="Karaoke"
				disabled={player.karaokeLoading}
				onclick={toggleKaraoke}
				in:fadeOnly={{ duration: 200 }}
				out:fadeOnly={{ duration: 150 }}
			>
				{#if player.karaokeLoading}
					<span class="karaoke-spin" aria-hidden="true"></span>
				{:else}
					<Icon name="micSing" size={20} />
				{/if}
			</button>
		{/if}
	{:else}
		<div class="nothing">
			<Icon name="note" size={56} />
			<p>Not Playing</p>
		</div>
	{/if}
</div>

<style>
	.np {
		position: fixed;
		inset: 0;
		z-index: 50;
		color: #fff;
		background: #3a3a3c;
		overflow: hidden;
		contain: layout style paint;
		display: flex;
		flex-direction: column;
		transition: transform 0.25s ease;
		--text: #fff;
		--text-2: rgb(255 255 255 / 0.6);
		--slider-fill: rgb(255 255 255 / 0.62);
		--slider-track: rgb(255 255 255 / 0.2);
	}
	/* Only suppress the snap-back transition while the finger is down. A class
	   avoids rewriting the inline `transition` property on every touch frame. */
	.np.dragging {
		transition: none;
	}

	/* ---- backdrop --------------------------------------------------------------- */
	.backdrop {
		position: absolute;
		inset: 0;
		z-index: -1;
		background: #1c1c1e;
		contain: strict;
		overflow: hidden;
	}
	.backdrop-layer {
		position: absolute;
		inset: 0;
		overflow: hidden;
		pointer-events: none;
	}
	.backdrop-layer.active {
		z-index: 1;
		opacity: 1;
	}
	.backdrop-layer.incoming {
		z-index: 2;
		opacity: 0;
		transition: opacity 6.5s cubic-bezier(0.4, 0, 0.2, 1);
		will-change: opacity;
	}
	.backdrop-layer.incoming.fading-in {
		opacity: 1;
	}
	.backdrop-canvas {
		position: absolute;
		inset: -15%;
		width: 130%;
		height: 130%;
		z-index: 0;
		opacity: 0.85;
		pointer-events: none;
		transform: scale(1.05);
	}
	.tint {
		position: absolute;
		inset: 0;
		z-index: 1;
		background: radial-gradient(
				110% 70% at 20% 0%,
				color-mix(in srgb, var(--accent, var(--top)) 70%, transparent),
				transparent 70%
			),
			radial-gradient(
				100% 60% at 85% 25%,
				color-mix(in srgb, var(--top) 70%, transparent),
				transparent 75%
			),
			linear-gradient(
				180deg,
				color-mix(in srgb, var(--top) 40%, transparent) 0%,
				color-mix(in srgb, var(--bottom) 85%, #000 15%) 100%
			);
		overflow: hidden;
	}
	.np.closing {
		background: var(--chrome-strong, rgba(30, 30, 30, 0.95));
	}
	/* The sheet clips down onto the mini pill while it closes. Paint that strip
	   with the mini player's own background from the very first frame, otherwise
	   the tinted backdrop (#1c1c1e + gradient) shows through and the colour jumps
	   the instant the sheet is removed and the real mini player takes over. */
	.np.closing .backdrop {
		background: var(--chrome-strong, rgba(30, 30, 30, 0.95));
	}
	.np.closing .backdrop::after {
		display: none;
	}
	.np.closing .tint {
		opacity: 0;
		transition: none;
	}
	.mesh-aura {
		position: absolute;
		inset: -15%;
		background: radial-gradient(
			circle at 50% 30%,
			var(--glow, transparent) 0%,
			transparent 60%
		);
		opacity: 0.65;
		pointer-events: none;
	}
	.backdrop::after {
		content: "";
		position: absolute;
		inset: 0;
		z-index: 3;
		background: linear-gradient(
			to bottom,
			transparent 55%,
			rgb(0 0 0 / 0.18)
		);
	}

	/* ---- header --------------------------------------------------------------- */
	.grab {
		position: relative;
		z-index: 2;
		flex-shrink: 0;
		display: flex;
		justify-content: center;
		padding-top: max(6px, env(safe-area-inset-top));
	}
	.dismiss {
		height: 28px;
		width: 100px;
		display: grid;
		place-items: center;
		color: rgb(255 255 255 / 0.7);
	}
	.show-controls {
		position: absolute;
		right: max(16px, env(safe-area-inset-right));
		bottom: max(16px, env(safe-area-inset-bottom));
		z-index: 20;
		width: 30px;
		height: 30px;
		display: grid;
		place-items: center;
		border-radius: 50%;
		color: rgb(255 255 255 / 0.8);
		background: rgb(0 0 0 / 0.2);
		animation: show-controls-in 0.35s ease both;
	}
	.show-controls:active {
		opacity: 0.7;
	}
	.show-controls :global(svg) {
		transform: rotate(180deg);
	}
	@keyframes show-controls-in {
		from {
			opacity: 0;
			transform: translateY(-6px) scale(0.85);
		}
		to {
			opacity: 1;
			transform: translateY(0) scale(1);
		}
	}
	.dismiss :global(svg) {
		display: none;
	}
	.pill {
		width: 36px;
		height: 5px;
		border-radius: 3px;
		background: rgb(255 255 255 / 0.4);
	}

	/* ---- layout --------------------------------------------------------------- */
	.layout {
		position: relative;
		z-index: 1;
		flex: 1;
		min-height: 0;
		display: flex;
		justify-content: center;
		gap: 10vw;
		padding: 0 28px max(12px, env(safe-area-inset-bottom));
	}
	.main {
		width: min(100%, 440px);
		display: flex;
		flex-direction: column;
		min-height: 0;
	}
	/* Layout changes are NOT transitioned in CSS: the FLIP in the script animates
	   [data-flip] elements with transforms instead (compositor only). No permanent
	   will-change: running animations get their own layer anyway, and keeping six
	   (the art is ~7MB at 3x) promoted all the time just wastes GPU memory. */
	[data-flip] {
		transform-origin: 0 0;
	}
	.art-row {
		flex: 0 1 auto;
		min-height: 0;
		display: flex;
		align-items: center;
		justify-content: center;
		gap: 12px;
		padding-top: 14px;
	}
	.art-row:not(.mini) {
		gap: 0;
	}
	.art-wrap {
		position: relative;
		z-index: 2;
		flex-shrink: 0;
		width: min(100%, 50vh);
	}

	.main {
		position: relative;
	}
	.mv-video {
		position: absolute;
		inset: 0;
		z-index: 3;
		width: 100%;
		height: 100%;
		object-fit: contain;
		background: #000;
		border-radius: var(--art-radius, 14px);
	}
	.mv-video.prep {
		opacity: 0;
		pointer-events: none;
	}
	.mv-fs {
		position: absolute;
		right: 10px;
		bottom: 10px;
		z-index: 4;
		width: 32px;
		height: 32px;
		border: 0;
		border-radius: 8px;
		background: rgb(0 0 0 / 0.55);
		color: #fff;
		display: grid;
		place-items: center;
		cursor: pointer;
	}
	/* Diffused ambient glow halo directly behind the artwork (Apple Music / BitChord) */
	.art-row:not(.mini) .art-wrap::before {
		content: "";
		position: absolute;
		inset: -8%;
		border-radius: 28px;
		background: radial-gradient(
			circle at 50% 50%,
			color-mix(
					in srgb,
					var(--accent, var(--glow, transparent)) 50%,
					transparent
				)
				0%,
			transparent 75%
		);
		opacity: 0.9;
		pointer-events: none;
		z-index: 0;
		transform: scale(1.08);
	}
	.art {
		position: relative;
		z-index: 1;
		width: 100%;
		--art-radius: 14px;
		--art-shadow: 0 16px 48px var(--glow, rgb(0 0 0 / 0.35));
		transition: transform 0.55s cubic-bezier(0.3, 1.35, 0.5, 1);
		transform-origin: center 40%;
	}
	.art.paused {
		transform: scale(0.85);
		--art-shadow: 0 8px 22px rgb(0 0 0 / 0.25);
	}
	.art-layers {
		position: relative;
		width: 100%;
		aspect-ratio: 1;
		border-radius: var(--art-radius, 14px);
	}
	.art-layer {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
		border-radius: var(--art-radius, 14px);
		overflow: hidden;
	}
	.art-layer.active {
		z-index: 1;
		opacity: 1;
	}
	.art-layer.incoming {
		z-index: 2;
		opacity: 0;
		transition: opacity 6.5s cubic-bezier(0.4, 0, 0.2, 1);
		will-change: opacity;
	}
	.art-layer.incoming.fading-in {
		opacity: 1;
	}
	/* On mobile, the row also carries the compact title/buttons — collapsed to
	   zero width (and hidden) whenever the art is at full size, since the art
	   itself already claims all the row's width at that point. */
	.meta {
		position: relative;
		z-index: 1;
		flex: 1;
		min-width: 0;
		overflow: hidden;
		display: flex;
		flex-direction: column;
	}
	.compact-caption {
		display: flex;
		flex-direction: column;
		min-width: 0;
	}
	.art-row:not(.mini) .meta,
	.art-row:not(.mini) .meta-btn {
		width: 0;
		flex: 0;
		flex-shrink: 1;
		overflow: hidden;
		opacity: 0;
		pointer-events: none;
	}
	.art-row.mini .meta,
	.art-row.mini .meta-btn {
		opacity: 1;
	}
	.controls {
		flex: 1;
		min-height: 0;
		display: flex;
		flex-direction: column;
		justify-content: space-evenly;
		gap: 10px;
		padding-top: 22px;
		/* Only compositor properties: hiding/showing never re-lays out the page.
		   (Layout changes when a panel opens are animated by the FLIP instead.) */
		transition:
			opacity 0.45s ease,
			transform 0.45s ease;
	}
	.controls.controls-hidden {
		opacity: 0;
		transform: translateY(18px);
		pointer-events: none;
	}

	.controls-hidden .fade-notice-text,
	.controls-hidden .karaoke-spin,
	.controls-hidden .loading-ring {
		animation-play-state: paused;
	}

	/* ---- title row ------------------------------------------------------------ */
	.info {
		display: flex;
		align-items: center;
		gap: 12px;
	}
	.text-stage {
		flex: 1;
		min-width: 0;
		display: grid;
		grid-template-columns: 1fr;
		grid-template-rows: 1fr;
		align-items: center;
	}
	.text-stage > .text {
		grid-area: 1 / 1;
		width: 100%;
	}
	.text {
		flex: 1;
		min-width: 0;
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		gap: 1px;
	}
	.text :global(.title) {
		font-size: 20px;
		font-weight: 600;
		letter-spacing: -0.01em;
		max-width: 100%;
	}
	:global(.artist) {
		font-size: 19px;
		color: rgb(255 255 255 / 0.58);
		max-width: 100%;
		text-align: left;
	}
	:global(.artist a:hover) {
		text-decoration: underline;
	}
	.round {
		width: 30px;
		height: 30px;
		flex-shrink: 0;
		border-radius: 50%;
		display: grid;
		place-items: center;
		color: #fff;
		background: rgb(255 255 255 / 0.14);
	}
	.karaoke-spin {
		width: 13px;
		height: 13px;
		border-radius: 50%;
		border: 2px solid rgb(255 255 255 / 0.3);
		border-top-color: #fff;
		animation: karaoke-spin 0.8s linear infinite;
	}
	@keyframes karaoke-spin {
		to {
			transform: rotate(360deg);
		}
	}
	.round.on {
		background: rgb(255 255 255 / 0.28);
	}

	/* ---- progress ------------------------------------------------------------- */
	.progress :global(.slider) {
		--h: 6px;
		contain: layout paint;
	}
	@media (hover: hover) and (pointer: fine) {
		.progress :global(.slider:hover) {
			--h: 10px;
		}
	}
	.progress :global(.slider.dragging) {
		--h: 10px;
	}
	.times {
		display: grid;
		grid-template-columns: 1fr auto 1fr;
		align-items: center;
		margin-top: 4px;
		font-size: 11px;
		font-weight: 600;
		color: rgb(255 255 255 / 0.42);
		font-variant-numeric: tabular-nums;
	}
	.times-center {
		display: grid;
		grid-template-columns: 1fr;
		grid-template-rows: 1fr;
		place-items: center;
		justify-self: center;
	}
	.times-center > * {
		grid-area: 1 / 1;
	}
	.sing-label {
		color: rgb(255 255 255 / 0.84);
		font-size: 14px;
		font-weight: 500;
	}
	.progress {
		position: relative;
	}
	.sing-float {
		position: absolute;
		right: 0;
		bottom: calc(100% + 12px);
		width: 34px;
		height: 34px;
		border-radius: 9px;
		display: grid;
		place-items: center;
		color: #fff;
		background: rgb(255 255 255 / 0.14);
		transition:
			background-color 0.2s ease,
			color 0.2s ease;
	}
	.sing-float.on {
		color: rgb(0 0 0 / 0.75);
		background: rgb(255 255 255 / 0.85);
	}
	.times .right {
		text-align: right;
	}
	.quality-badge {
		cursor: pointer;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 4px;
		height: auto;
		padding: 0;
		border: 0;
		border-radius: 0;
		background: none;
		color: rgb(255 255 255 / 0.84);
		font-size: 14px;
		font-weight: 500;
		letter-spacing: 0.01em;
		transition: opacity 0.18s ease;
		max-width: 210px;
		user-select: none;
	}
	.quality-badge:hover {
		opacity: 0.78;
	}
	.quality-badge:active {
		opacity: 0.6;
	}
	.mv-quality {
		cursor: default;
	}
	.mv-quality:hover,
	.mv-quality:active {
		opacity: 1;
	}
	.badge-text {
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	/* Subtle crossfade notice: Apple-style shimmer sweep + gentle icon pulse between timestamps */
	.fade-notice {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 6px;
		color: rgb(255 255 255 / 0.84);
		font-size: 14px;
		font-weight: 500;
		letter-spacing: 0.01em;
		text-transform: none;
		max-width: 210px;
		user-select: none;
	}
	.fade-notice :global(svg) {
		opacity: 0.85;
		flex-shrink: 0;
		animation: mixPulse 2.2s ease-in-out infinite;
	}
	.fade-notice-text {
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
		background: linear-gradient(
			90deg,
			rgb(255 255 255 / 0.52) 0%,
			rgb(255 255 255 / 0.52) 38%,
			rgb(255 255 255 / 0.98) 50%,
			rgb(255 255 255 / 0.52) 62%,
			rgb(255 255 255 / 0.52) 100%
		);
		background-size: 300% 100%;
		background-position: 100% 0;
		-webkit-background-clip: text;
		background-clip: text;
		color: transparent;
		animation: mixShimmer 2.4s cubic-bezier(0.4, 0, 0.2, 1) infinite;
	}
	@keyframes mixShimmer {
		0% {
			background-position: 100% 0;
		}
		100% {
			background-position: 0% 0;
		}
	}
	/* background-position is a paint property: on phones this repaints the text
	   every frame for as long as a crossfade notice is visible. Keep the gradient,
	   drop the animation. */
	@media (max-width: 899px), (pointer: coarse) {
		.fade-notice-text {
			animation: none;
			background-position: 50% 0;
		}
	}
	@keyframes mixPulse {
		0%,
		100% {
			opacity: 0.65;
			transform: scale(0.96);
		}
		50% {
			opacity: 1;
			transform: scale(1.06);
		}
	}
	@media (prefers-reduced-motion: reduce) {
		.fade-notice :global(svg) {
			animation: none;
		}
		.fade-notice-text {
			animation: none;
			background: none;
			color: rgb(255 255 255 / 0.68);
		}
	}
	.quality {
		font-size: 11px;
		font-weight: 600;
		letter-spacing: 0.01em;
	}
	.active-timer-text {
		color: #ffd60a;
	}
	.active-timer-text :global(svg) {
		display: inline-block;
		margin-right: 2px;
		vertical-align: -1.5px;
	}
	.quality.muted {
		color: #ffd60a;
	}

	/* ---- audio specs modal (Apple iOS inset-grouped sheet) ------------------- */
	.specs-overlay {
		position: absolute;
		inset: 0;
		z-index: 60;
		background: rgb(0 0 0 / 0.6);
		display: flex;
		align-items: center;
		justify-content: center;
		padding: 16px;
	}
	.specs-sheet {
		width: 100%;
		max-width: 360px;
		max-height: calc(100% - 16px);
		overflow-y: auto;
		background: rgb(28 28 30 / 0.96);
		border: 0.5px solid rgb(255 255 255 / 0.16);
		border-radius: 24px;
		padding: 18px 16px 16px;
		box-shadow:
			0 24px 64px rgb(0 0 0 / 0.55),
			inset 0 0.5px 0 rgb(255 255 255 / 0.14);
		color: #fff;
		scrollbar-width: none;
	}
	.specs-sheet::-webkit-scrollbar {
		display: none;
	}
	.specs-header {
		display: flex;
		align-items: center;
		justify-content: space-between;
		margin-bottom: 16px;
		padding: 0 2px;
	}
	.specs-title-row {
		display: flex;
		align-items: center;
		gap: 8px;
	}
	.specs-title-row h3 {
		margin: 0;
		font-size: 17px;
		font-weight: 700;
		letter-spacing: -0.015em;
	}
	.specs-badge {
		font-size: 10px;
		font-weight: 600;
		letter-spacing: 0.03em;
		text-transform: uppercase;
		padding: 2px 7px;
		border-radius: 999px;
		background: rgb(255 255 255 / 0.14);
		border: 0.5px solid rgb(255 255 255 / 0.18);
		color: rgb(255 255 255 / 0.92);
	}
	.specs-close {
		width: 28px;
		height: 28px;
		border-radius: 50%;
		background: rgb(255 255 255 / 0.12);
		color: rgb(255 255 255 / 0.78);
		display: flex;
		align-items: center;
		justify-content: center;
		cursor: pointer;
		transition:
			background 0.15s ease,
			color 0.15s ease;
	}
	.specs-close:hover {
		background: rgb(255 255 255 / 0.22);
		color: #fff;
	}
	.specs-section + .specs-section {
		margin-top: 14px;
	}
	.specs-section-title {
		display: block;
		padding: 0 12px 6px;
		font-size: 11px;
		font-weight: 600;
		letter-spacing: 0.04em;
		text-transform: uppercase;
		color: rgb(255 255 255 / 0.48);
	}
	.specs-group {
		margin: 0;
		background: rgb(255 255 255 / 0.07);
		border: 0.5px solid rgb(255 255 255 / 0.08);
		border-radius: 14px;
		overflow: hidden;
	}
	.specs-row {
		position: relative;
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 12px;
		padding: 9px 14px;
		font-size: 13px;
	}
	.specs-row + .specs-row::before {
		content: "";
		position: absolute;
		top: 0;
		left: 14px;
		right: 0;
		height: 0.5px;
		background: rgb(255 255 255 / 0.1);
	}
	.quality-option {
		width: 100%;
		color: #fff;
		text-align: left;
		transition: background 0.15s ease;
	}
	.quality-option:hover:not(:disabled) {
		background: rgb(255 255 255 / 0.06);
	}
	.quality-option:disabled {
		opacity: 0.55;
	}
	.quality-copy {
		display: flex;
		flex-direction: column;
		gap: 1px;
		min-width: 0;
	}
	.quality-label {
		font-size: 13.5px;
		font-weight: 500;
		color: #fff;
	}
	.quality-option small {
		font-size: 11.5px;
		color: rgb(255 255 255 / 0.5);
	}
	.quality-check {
		color: var(--accent, #fa2d48);
		display: flex;
		align-items: center;
		flex-shrink: 0;
	}
	.specs-list dt {
		color: rgb(255 255 255 / 0.58);
		font-weight: 400;
		flex-shrink: 0;
	}
	.specs-list dd {
		margin: 0;
		color: #fff;
		font-weight: 500;
		text-align: right;
		font-variant-numeric: tabular-nums;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.specs-list dd.highlight {
		color: color-mix(in srgb, var(--accent, #30d158) 72%, #fff 28%);
		font-weight: 600;
	}

	/* ---- transport ------------------------------------------------------------ */
	.transport {
		display: flex;
		justify-content: center;
		align-items: center;
		gap: clamp(28px, 11vw, 56px);
	}
	.transport button {
		display: grid;
		place-items: center;
		width: 68px;
		height: 68px;
		border-radius: 50%;
		color: #fff;
		transition:
			opacity 0.14s ease,
			background 0.14s ease;
	}
	.transport button:active {
		opacity: 0.7;
		background: rgb(255 255 255 / 0.12);
	}

	/* ---- volume --------------------------------------------------------------- */
	.volume {
		display: flex;
		align-items: center;
		gap: 12px;
		color: rgb(255 255 255 / 0.5);
	}
	.volume button {
		display: grid;
		place-items: center;
		color: inherit;
	}
	.volume :global(.slider) {
		--h: 6px;
	}

	/* ---- footer --------------------------------------------------------------- */
	.bottom {
		display: grid;
		grid-template-columns: 1fr auto 1fr;
		align-items: center;
		padding: 2px 10px 0;
	}
	.foot {
		width: 40px;
		height: 34px;
		border-radius: 9px;
		display: grid;
		place-items: center;
		color: rgb(255 255 255 / 0.55);
	}
	.foot:last-child {
		justify-self: end;
	}
	.foot.on {
		color: rgb(0 0 0 / 0.75);
		background: rgb(255 255 255 / 0.85);
	}
	.foot:disabled {
		opacity: 0.35;
		cursor: default;
	}
	.output {
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 3px;
		color: rgb(255 255 255 / 0.55);
		font-size: 11px;
		font-weight: 500;
	}
	.output.connected {
		color: #fff;
	}
	.output.stalled {
		color: #ffd60a;
	}

	/* ---- side panel (lyrics / queue) ------------------------------------------ */
	.panel {
		width: min(48vw, 780px);
		min-height: 0;
		position: relative;
		flex: 0 1 min(48vw, 780px);
	}
	.panel-view {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
		/* Inactive layers stay mounted (keeps am-lyrics loaded and the queue's scroll
		   position) but stop painting; switching is a plain opacity crossfade.
		   `visibility` flips at the end of the fade on the way out and immediately
		   on the way in, so only compositor work happens per frame. */
		opacity: 0;
		visibility: hidden;
		pointer-events: none;
		transition:
			opacity 0.22s ease,
			visibility 0.22s;
	}
	.panel-view.on {
		opacity: 1;
		visibility: visible;
		pointer-events: auto;
		z-index: 1;
	}
	@media (prefers-reduced-motion: reduce) {
		.panel-view {
			transition: none;
		}
	}
	.panel-fill {
		position: absolute;
		inset: 0;
	}
	.nothing {
		flex: 1;
		display: grid;
		place-content: center;
		justify-items: center;
		color: rgb(255 255 255 / 0.5);
		font-size: 20px;
		font-weight: 600;
	}

	/* ---- phones --------------------------------------------------------------- */
	@media (max-width: 899px) {
		.np {
			border-radius: 24px 24px 0 0;
		}
		.layout {
			flex-direction: column;
			gap: 0;
		}
		.main {
			/* positioned so the leaving panel (absolute) anchors correctly */
			position: relative;
			width: 100%;
			flex: 1;
			display: flex;
			flex-direction: column;
			min-height: 0;
		}
		.mobile-panel {
			padding-top: 10px;
		}
		.art-row.mini {
			padding-top: 0;
		}
		.art-row.mini .art-wrap {
			width: 56px;
		}
		.art-row.mini .art {
			--art-radius: 6px;
		}
		.compact-caption :global(.c-title) {
			font-weight: 600;
			font-size: 16px;
		}
		:global(.c-artist) {
			color: rgb(255 255 255 / 0.58);
			font-size: 15px;
		}
		.panel-mobile {
			flex: 1;
			min-height: 0;
			width: auto;
			margin: 0 -12px 0;
			mask-image: linear-gradient(
				to bottom,
				#000 0%,
				#000 calc(100% - 200px),
				transparent calc(100% - 178px),
				transparent 100%
			);
			-webkit-mask-image: linear-gradient(
				to bottom,
				#000 0%,
				#000 calc(100% - 200px),
				transparent calc(100% - 178px),
				transparent 100%
			);
		}
		.controls.panel-open {
			flex: 0 0 auto;
			max-height: 260px;
			padding-top: 10px;
			gap: 4px;
		}
		/* With lyrics open the controls float over the bottom of the panel, so
		   auto-hiding them is a pure fade/slide: the lyrics area keeps its size
		   instead of re-laying out (and re-scrolling) every frame. */
		.controls.overlay {
			position: absolute;
			left: 0;
			right: 0;
			bottom: 0;
			z-index: 2;
			margin: 0 -12px;
			padding: 28px 12px 0;
		}
		.mobile-panel:has(.controls.overlay) .panel-mobile {
			margin-bottom: 0;
		}
		.mobile-panel:has(.controls.overlay.controls-hidden) .panel-mobile {
			mask-image: linear-gradient(
				to bottom,
				#000 0%,
				#000 calc(100% - 80px),
				transparent 100%
			);
			-webkit-mask-image: linear-gradient(
				to bottom,
				#000 0%,
				#000 calc(100% - 80px),
				transparent 100%
			);
		}
	}

	/* ---- desktop -------------------------------------------------------------- */
	@media (min-width: 900px) {
		.layout {
			position: relative;
		}
		.pill {
			display: none;
		}
		.dismiss {
			width: 28px;
			position: absolute;
			left: 20px;
			top: 16px;
		}
		.sing-corner {
			position: absolute;
			right: max(20px, env(safe-area-inset-right));
			bottom: max(20px, env(safe-area-inset-bottom));
			z-index: 20;
			width: 40px;
			height: 40px;
			border-radius: 50%;
			display: grid;
			place-items: center;
			color: #fff;
			background: rgb(255 255 255 / 0.22);
			transition:
				background-color 0.2s ease,
				color 0.2s ease;
		}
		.sing-corner.on {
			background: rgb(255 255 255 / 0.9);
			color: #000;
		}
		.sing-corner:disabled {
			cursor: wait;
		}
		.dismiss :global(svg) {
			display: block;
		}
		.grab {
			height: 52px;
		}
		@media (display-mode: window-controls-overlay) {
			.grab {
				-webkit-app-region: drag;
			}
			.dismiss {
				-webkit-app-region: no-drag;
			}
		}
		.main {
			width: min(40vw, 440px);
			justify-content: center;
			transition:
				width 0.55s var(--spring-gentle),
				transform 0.55s var(--spring-gentle);
		}
		.main.panel-shift {
			transform: translateX(calc((min(48vw, 780px) + 10vw) / -2));
		}
		.panel-desktop {
			position: absolute;
			top: 0;
			bottom: 0;
			left: calc(50% + (min(40vw, 440px) + 10vw - min(48vw, 780px)) / 2);
			flex: none;
		}
		.controls {
			flex: 0 0 auto;
			gap: 18px;
		}
	}

	/* Overlay chrome pinned to the cover: shares .art's paused zoom so the
	   toggle stays glued to the artwork's corner while it scales. */
	.art-chrome {
		position: absolute;
		inset: 0;
		z-index: 5;
		pointer-events: none;
		transform-origin: center 40%;
		transition: transform 0.55s cubic-bezier(0.3, 1.35, 0.5, 1);
	}
	.art-chrome.paused {
		transform: scale(0.85);
	}
	.mv-toggle {
		position: absolute;
		top: 10px;
		right: 10px;
		pointer-events: auto;
		display: inline-flex;
		padding: 3px;
		border-radius: 999px;
		background: rgb(0 0 0 / 0.55);
	}
	.mv-thumb {
		position: absolute;
		top: 3px;
		left: 3px;
		width: 34px;
		height: calc(100% - 6px);
		border-radius: 999px;
		background: #fff;
		z-index: 0;
		transition: transform 0.22s cubic-bezier(0.34, 1.3, 0.5, 1);
	}
	.mv-thumb.right {
		transform: translateX(34px);
	}
	.mv-toggle button {
		position: relative;
		z-index: 1;
		width: 34px;
		height: 26px;
		padding: 0;
		border: 0;
		border-radius: 999px;
		background: transparent;
		color: #fff;
		display: grid;
		place-items: center;
		cursor: pointer;
	}
	.mv-toggle button.on {
		color: #000;
	}
	.mv-toggle button.busy svg {
		visibility: hidden;
	}
	.mv-toggle button.busy::after {
		content: "";
		position: absolute;
		inset: 0;
		margin: auto;
		width: 14px;
		height: 14px;
		border: 2px solid rgb(255 255 255 / 0.3);
		border-top-color: #fff;
		border-radius: 50%;
		animation: mv-spin 0.8s linear infinite;
	}
	@keyframes mv-spin {
		to {
			transform: rotate(360deg);
		}
	}
	.mv-center {
		position: absolute;
		inset: 0;
		margin: auto;
		width: 64px;
		height: 64px;
		border: 0;
		border-radius: 999px;
		background: rgb(0 0 0 / 0.42);
		display: grid;
		place-items: center;
		z-index: 4;
		cursor: pointer;
	}

	@media (prefers-color-scheme: light) {
		.np:not(.video-on) {
			--np-ink: color-mix(
				in oklab,
				var(--np-bottom, #1d1d1f) 76%,
				#0c0c0e
			);
			--np-ink-2: color-mix(in oklab, var(--np-ink) 64%, transparent);
			--np-ink-3: color-mix(in oklab, var(--np-ink) 46%, transparent);
			--np-ink-accent: color-mix(
				in oklab,
				var(--np-accent, #1d1d1f) 58%,
				#121214
			);
			--np-fill: color-mix(
				in oklab,
				var(--np-accent, #767680) 13%,
				transparent
			);
			--np-fill-strong: color-mix(
				in oklab,
				var(--np-accent, #767680) 24%,
				transparent
			);
			--np-hover: color-mix(in oklab, var(--np-ink) 7%, transparent);
			--np-border: color-mix(in oklab, var(--np-ink) 11%, transparent);
			color: var(--np-ink);
			background: color-mix(in oklab, var(--np-top, #ffffff) 6%, #ffffff);
			--text: var(--np-ink);
			--text-2: var(--np-ink-2);
			--slider-fill: color-mix(in oklab, var(--np-ink) 74%, transparent);
			--slider-track: color-mix(in oklab, var(--np-ink) 16%, transparent);
		}
		.np:not(.video-on) .backdrop {
			background: color-mix(in oklab, var(--np-top, #ffffff) 6%, #ffffff);
		}
		.np:not(.video-on).closing,
		.np:not(.video-on).closing .backdrop {
			background: var(--chrome-strong, rgb(248 248 248 / 0.97));
		}
		.np:not(.video-on) .backdrop-canvas {
			opacity: 0.45;
		}
		.np:not(.video-on) .tint {
			background: radial-gradient(
					120% 70% at 50% 42%,
					color-mix(in srgb, var(--top) 20%, transparent),
					transparent 72%
				),
				linear-gradient(
					180deg,
					color-mix(in oklab, var(--top) 4%, #ffffff) 0,
					color-mix(in oklab, var(--top) 4%, #ffffff)
						calc(env(safe-area-inset-top, 0px) + 12px),
					color-mix(in oklab, var(--top) 6%, #ffffff)
						calc(env(safe-area-inset-top, 0px) + 104px),
					color-mix(in oklab, var(--top) 6%, rgb(255 255 255 / 0.82))
						38%,
					color-mix(
							in oklab,
							var(--bottom) 10%,
							rgb(255 255 255 / 0.88)
						)
						100%
				);
		}
		.np:not(.video-on) .mesh-aura {
			opacity: 0.35;
		}
		@media (max-width: 899px) {
			.np:not(.video-on) {
				background: color-mix(in oklab, var(--np-top, #ffffff) 4%, #ffffff);
			}
			.np:not(.video-on) .backdrop {
				background: color-mix(in oklab, var(--np-top, #ffffff) 4%, #ffffff);
			}
			.np:not(.video-on) .backdrop-canvas {
				opacity: 0.36;
			}
			.np:not(.video-on) .tint {
				background: radial-gradient(
						120% 70% at 50% 42%,
						color-mix(in srgb, var(--top) 14%, transparent),
						transparent 72%
					),
					linear-gradient(
						180deg,
						color-mix(in oklab, var(--top) 3%, #ffffff) 0,
						color-mix(in oklab, var(--top) 3%, #ffffff)
							calc(env(safe-area-inset-top, 0px) + 12px),
						color-mix(in oklab, var(--top) 4%, #ffffff)
							calc(env(safe-area-inset-top, 0px) + 104px),
						color-mix(in oklab, var(--top) 4%, rgb(255 255 255 / 0.82))
							38%,
						color-mix(
								in oklab,
								var(--bottom) 7%,
								rgb(255 255 255 / 0.88)
							)
							100%
					);
			}
			.np:not(.video-on) .mesh-aura {
				opacity: 0.25;
			}
		}
		.np:not(.video-on) .backdrop::after {
			background: none;
		}
		.np:not(.video-on) .dismiss {
			color: var(--np-ink-3);
		}
		.np:not(.video-on) .pill {
			background: color-mix(in oklab, var(--np-ink) 26%, transparent);
		}
		.np:not(.video-on) .show-controls {
			color: var(--np-ink);
			background: color-mix(
				in oklab,
				var(--np-accent, #767680) 16%,
				transparent
			);
		}
		.np:not(.video-on) .sing-corner {
			color: var(--np-ink);
			background: var(--np-fill);
		}
		.np:not(.video-on) .sing-corner.on {
			color: #fff;
			background: var(--np-ink-accent);
		}
		.np:not(.video-on) :global(.artist),
		.np:not(.video-on) :global(.c-artist) {
			color: var(--np-ink-2);
		}
		.np:not(.video-on) .round {
			color: var(--np-ink);
			background: var(--np-fill);
		}
		.np:not(.video-on) .round.on {
			background: var(--np-fill-strong);
		}
		.np:not(.video-on) .karaoke-spin {
			border-color: color-mix(in oklab, var(--np-ink) 25%, transparent);
			border-top-color: var(--np-ink);
		}
		.np:not(.video-on) .times {
			color: color-mix(in oklab, var(--np-ink) 52%, transparent);
		}
		.np:not(.video-on) .quality-badge,
		.np:not(.video-on) .sing-label,
		.np:not(.video-on) .fade-notice {
			color: color-mix(in oklab, var(--np-ink) 82%, transparent);
		}
		.np:not(.video-on) .fade-notice-text {
			background: linear-gradient(
				90deg,
				color-mix(in oklab, var(--np-ink) 45%, transparent) 0%,
				color-mix(in oklab, var(--np-ink) 45%, transparent) 38%,
				color-mix(in oklab, var(--np-ink) 95%, transparent) 50%,
				color-mix(in oklab, var(--np-ink) 45%, transparent) 62%,
				color-mix(in oklab, var(--np-ink) 45%, transparent) 100%
			);
			background-size: 300% 100%;
			-webkit-background-clip: text;
			background-clip: text;
		}
		.np:not(.video-on) .sing-float {
			color: var(--np-ink);
			background: var(--np-fill);
		}
		.np:not(.video-on) .sing-float.on {
			color: #fff;
			background: var(--np-ink-accent);
		}
		.np:not(.video-on) .transport button {
			color: var(--np-ink);
		}
		.np:not(.video-on) .transport button:active {
			background: var(--np-hover);
		}
		.np:not(.video-on) .volume {
			color: var(--np-ink-2);
		}
		.np:not(.video-on) .foot,
		.np:not(.video-on) .output {
			color: var(--np-ink-2);
		}
		.np:not(.video-on) .foot.on {
			color: #fff;
			background: var(--np-ink-accent);
		}
		.np:not(.video-on) .output.connected {
			color: var(--np-ink);
		}
		.np:not(.video-on) .output.stalled,
		.np:not(.video-on) .active-timer-text,
		.np:not(.video-on) .quality.muted {
			color: #b25000;
		}
		.np:not(.video-on) .specs-sheet {
			background: color-mix(
				in oklab,
				var(--np-top, #ffffff) 6%,
				rgb(255 255 255 / 0.92)
			);
			border-color: var(--np-border);
			color: var(--np-ink);
		}
		.np:not(.video-on) .specs-badge {
			background: var(--np-fill);
			border-color: var(--np-border);
			color: var(--np-ink);
		}
		.np:not(.video-on) .specs-close {
			background: var(--np-fill);
			color: color-mix(in oklab, var(--np-ink) 80%, transparent);
		}
		.np:not(.video-on) .specs-section-title,
		.np:not(.video-on) .quality-option small,
		.np:not(.video-on) .specs-list dt,
		.np:not(.video-on) .nothing {
			color: var(--np-ink-2);
		}
		.np:not(.video-on) .specs-group {
			background: color-mix(
				in oklab,
				var(--np-accent, #767680) 8%,
				transparent
			);
			border-color: var(--np-border);
		}
		.np:not(.video-on) .specs-row + .specs-row::before {
			background: var(--np-border);
		}
		.np:not(.video-on) .quality-option,
		.np:not(.video-on) .quality-label,
		.np:not(.video-on) .specs-list dd {
			color: var(--np-ink);
		}
		.np:not(.video-on) .quality-option:hover:not(:disabled) {
			background: var(--np-hover);
		}
		.np:not(.video-on) .specs-list dd.highlight {
			color: #15803d;
		}
	}
</style>
