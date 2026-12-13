<script lang="ts">
	// Fullscreen "Music Video" player — black, minimal chrome, no blur.

	let {
		open = $bindable(false),
		title = "",
		artist = "",
		poster = "",
		src = "",
		audioSrc = "",
		startAt = 0,
		quality = $bindable(1080),
		qualities = [720, 1080],
		onclose = () => {},
		onquality = (_q: number) => {}
	}: {
		open?: boolean;
		title?: string;
		artist?: string;
		poster?: string;
		src?: string;
		audioSrc?: string;
		startAt?: number;
		quality?: number;
		qualities?: number[];
		onclose?: (time: number) => void;
		onquality?: (q: number) => void;
	} = $props();

	let videoEl: HTMLVideoElement | undefined = $state();
	let audioEl: HTMLAudioElement | undefined = $state();
	let playing = $state(false);
	let started = $state(false);
	let current = $state(0);
	let duration = $state(0);
	let chrome = $state(true);
	let qualityOpen = $state(false);
	let hideTimer: ReturnType<typeof setTimeout> | undefined;
	// Song position to open at; captured once per open so parent's timeupdates
	// (startAt changes) don't re-run the open effect.
	let pendingStart = 0;

	// Move the overlay to <body> so the app shell's transformed page wrapper
	// (and its fixed mini-player / tab bar) cannot paint above it.
	function portal(node: HTMLElement) {
		document.body.appendChild(node);
		return {
			destroy() {
				node.remove();
			}
		};
	}

	function bump() {
		chrome = true;
		if (hideTimer) clearTimeout(hideTimer);
		if (playing && !qualityOpen) {
			hideTimer = setTimeout(() => (chrome = false), 2500);
		}
	}

	function syncAudio() {
		if (!videoEl || !audioEl || !audioSrc) return;
		if (!open || videoEl.paused) {
			if (!audioEl.paused) audioEl.pause();
			return;
		}
		if (Math.abs(audioEl.currentTime - videoEl.currentTime) > 0.25) {
			audioEl.currentTime = videoEl.currentTime;
		}
		if (audioEl.paused) void audioEl.play().catch(() => {});
	}

	function toggle() {
		if (!videoEl) return;
		if (videoEl.paused) {
			void videoEl.play();
			syncAudio();
		} else {
			videoEl.pause();
			audioEl?.pause();
		}
		bump();
	}

	function seek(v: number) {
		if (videoEl) videoEl.currentTime = v;
		if (audioEl) audioEl.currentTime = v;
		current = v;
		bump();
	}

	function close() {
		const t = videoEl?.currentTime ?? current;
		videoEl?.pause();
		audioEl?.pause();
		open = false;
		onclose(t);
	}

	function pickQuality(q: number) {
		quality = q;
		qualityOpen = false;
		onquality(q);
		bump();
	}

	function fullscreen() {
		const el = videoEl?.parentElement ?? videoEl;
		if (!document.fullscreenElement) void el?.requestFullscreen?.();
		else void document.exitFullscreen?.();
	}

	function fmt(s: number): string {
		if (!Number.isFinite(s)) return "0:00";
		const m = Math.floor(s / 60);
		const sec = Math.floor(s % 60);
		return `${m}:${sec.toString().padStart(2, "0")}`;
	}

	function onKey(e: KeyboardEvent) {
		if (!open) return;
		if (e.key === "Escape") close();
		else if (e.key === " " || e.key === "k") {
			e.preventDefault();
			toggle();
		}
	}

	$effect(() => {
		if (open) {
			chrome = true;
			started = false;
			pendingStart = startAt;
			bump();
			void videoEl?.play().catch(() => {});
		} else {
			videoEl?.pause();
			audioEl?.pause();
		}
	});

	$effect(() => {
		window.addEventListener("keydown", onKey);
		return () => window.removeEventListener("keydown", onKey);
	});
</script>

{#if open}
	<div
		class="vp"
		class:hide-cursor={!chrome}
		use:portal
		role="dialog"
		aria-modal="true"
		aria-label="Music video"
		tabindex="-1"
		onpointermove={bump}
	>
		<video
			bind:this={videoEl}
			{src}
			{poster}
			muted={!!audioSrc}
			playsinline
			preload="auto"
			oncanplay={() => {
				if (!open) return;
				if (pendingStart > 0 && videoEl) {
					const se = videoEl.seekable;
					const end = se.length ? se.end(se.length - 1) : 0;
					const dur = Number.isFinite(videoEl.duration) && videoEl.duration > 0 ? videoEl.duration : end;
					const t = Math.max(0, Math.min(pendingStart, dur - 0.2));
					pendingStart = 0;
					if (t > 0) {
						videoEl.currentTime = t;
						if (audioEl) audioEl.currentTime = t;
						current = t;
					}
				}
				void videoEl?.play().catch(() => {});
				syncAudio();
			}}
			onclick={toggle}
			onplay={() => {
				playing = true;
				started = true;
				syncAudio();
				bump();
			}}
			onpause={() => {
				playing = false;
				audioEl?.pause();
				chrome = true;
			}}
			onwaiting={() => audioEl?.pause()}
			onplaying={() => syncAudio()}
			onseeked={() => {
				if (audioEl && videoEl) audioEl.currentTime = videoEl.currentTime;
			}}
			ontimeupdate={() => {
				current = videoEl?.currentTime ?? 0;
				syncAudio();
			}}
			onloadedmetadata={() => (duration = videoEl?.duration ?? 0)}
			onended={() => {
				playing = false;
				audioEl?.pause();
				chrome = true;
			}}
		></video>
		{#if audioSrc}
			<audio
				bind:this={audioEl}
				src={audioSrc}
				preload="auto"
				onloadedmetadata={() => {
					if (videoEl && audioEl && Math.abs(audioEl.currentTime - videoEl.currentTime) > 0.12)
						audioEl.currentTime = videoEl.currentTime;
				}}
				oncanplay={() => syncAudio()}
			></audio>
		{/if}

		<!-- Top chrome: back + title, quality chip on the right -->
		<div class="top" class:invisible={!chrome}>
			<button class="icon-btn" aria-label="Back" onclick={close}>
				<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 5l-7 7 7 7" /></svg>
			</button>
			<div class="meta">
				<div class="title">{title}</div>
				{#if artist}<div class="artist">{artist}</div>{/if}
			</div>
			<div class="quality-wrap">
				<button class="quality-chip" onclick={() => { qualityOpen = !qualityOpen; bump(); }}>
					{quality >= 2160 ? "4K" : `${quality}p`}
					<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6" /></svg>
				</button>
				{#if qualityOpen}
					<div class="quality-menu" role="menu">
						{#each qualities as q (q)}
							<button class="quality-item" class:on={q === quality} onclick={() => pickQuality(q)}>
								{q >= 2160 ? "4K — 2160p" : `${q}p`}
								{#if q === quality}
									<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6L9 17l-5-5" /></svg>
								{/if}
							</button>
						{/each}
					</div>
				{/if}
			</div>
		</div>

		<!-- Big center play/pause (paused state) -->
		{#if !playing}
			<button class="center-play" aria-label="Play" onclick={toggle}>
				<svg viewBox="0 0 24 24" width="34" height="34" fill="currentColor"><path d="M8 5v14l11-7z" /></svg>
			</button>
		{/if}

		<!-- Bottom chrome: thin scrubber + time -->
		<div class="bottom" class:invisible={!chrome || !started}>
			<div class="scrub">
				<input
					type="range"
					min="0"
					max={duration || 0}
					step="0.1"
					value={current}
					oninput={(e) => seek(Number((e.currentTarget as HTMLInputElement).value))}
					aria-label="Seek"
					style="--p:{duration ? (current / duration) * 100 : 0}%"
				/>
			</div>
			<div class="row">
				<button class="icon-btn sm" aria-label={playing ? "Pause" : "Play"} onclick={toggle}>
					{#if playing}
						<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><path d="M6 5h4v14H6zM14 5h4v14h-4z" /></svg>
					{:else}
						<svg viewBox="0 0 24 24" width="20" height="20" fill="currentColor"><path d="M8 5v14l11-7z" /></svg>
					{/if}
				</button>
				<span class="time">{fmt(current)} / {fmt(duration)}</span>
				<button class="icon-btn sm" aria-label="Fullscreen" onclick={fullscreen}>
					<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5" /></svg>
				</button>
			</div>
		</div>
	</div>
{/if}

<style>
	.vp {
		position: fixed;
		inset: 0;
		z-index: 1000;
		background: #000;
		color: #fff;
		user-select: none;
	}
	.vp.hide-cursor { cursor: none; }
	video {
		position: absolute;
		inset: 0;
		width: 100%;
		height: 100%;
		object-fit: contain;
		background: #000;
	}

	/* chrome scrims are gradients (no blur) */
	.top {
		position: absolute;
		top: 0;
		left: 0;
		right: 0;
		display: flex;
		align-items: center;
		gap: 10px;
		padding: max(12px, env(safe-area-inset-top)) 14px 12px;
		background: linear-gradient(to bottom, rgb(0 0 0 / 0.55), transparent);
		transition: opacity 0.2s ease;
	}
	.bottom {
		position: absolute;
		left: 0;
		right: 0;
		bottom: 0;
		padding: 10px 16px max(14px, env(safe-area-inset-bottom));
		background: linear-gradient(to top, rgb(0 0 0 / 0.6), transparent);
		transition: opacity 0.2s ease;
	}
	.top.invisible, .bottom.invisible { opacity: 0; pointer-events: none; }

	.icon-btn {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		width: 40px;
		height: 40px;
		border: 0;
		border-radius: 999px;
		background: transparent;
		color: #fff;
		cursor: pointer;
	}
	.icon-btn:hover { background: rgb(255 255 255 / 0.12); }
	.icon-btn:active { background: rgb(255 255 255 / 0.2); }
	.icon-btn.sm { width: 34px; height: 34px; }

	.meta { min-width: 0; flex: 1; }
	.title {
		font-size: 15px;
		font-weight: 650;
		letter-spacing: -0.01em;
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}
	.artist {
		font-size: 12px;
		color: rgb(255 255 255 / 0.66);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}

	.quality-wrap { position: relative; }
	.quality-chip {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		height: 30px;
		padding: 0 10px;
		border-radius: 999px;
		border: 1px solid rgb(255 255 255 / 0.22);
		background: transparent;
		color: #fff;
		font-size: 12px;
		font-weight: 600;
		cursor: pointer;
	}
	.quality-chip:hover { border-color: rgb(255 255 255 / 0.5); }
	.quality-menu {
		position: absolute;
		top: calc(100% + 8px);
		right: 0;
		min-width: 150px;
		padding: 6px;
		border-radius: 10px;
		background: #111;
		border: 1px solid rgb(255 255 255 / 0.14);
		display: grid;
		gap: 2px;
	}
	.quality-item {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		height: 34px;
		padding: 0 10px;
		border: 0;
		border-radius: 7px;
		background: transparent;
		color: rgb(255 255 255 / 0.85);
		font-size: 13px;
		cursor: pointer;
		text-align: left;
	}
	.quality-item:hover { background: rgb(255 255 255 / 0.08); }
	.quality-item.on { color: #fff; }

	.center-play {
		position: absolute;
		top: 50%;
		left: 50%;
		transform: translate(-50%, -50%);
		width: 68px;
		height: 68px;
		border: 0;
		border-radius: 999px;
		background: rgb(255 255 255 / 0.16);
		color: #fff;
		cursor: pointer;
		display: grid;
		place-items: center;
	}
	.center-play:hover { background: rgb(255 255 255 / 0.24); }

	.scrub { padding: 0 2px; }
	.scrub input[type="range"] {
		-webkit-appearance: none;
		appearance: none;
		width: 100%;
		height: 3px;
		border-radius: 2px;
		background: linear-gradient(
			to right,
			var(--accent) 0 var(--p, 0%),
			rgb(255 255 255 / 0.28) var(--p, 0%) 100%
		);
		outline: none;
		cursor: pointer;
	}
	.scrub input[type="range"]::-webkit-slider-thumb {
		-webkit-appearance: none;
		width: 12px;
		height: 12px;
		border-radius: 50%;
		background: #fff;
	}
	.scrub input[type="range"]::-moz-range-thumb {
		width: 12px;
		height: 12px;
		border: 0;
		border-radius: 50%;
		background: #fff;
	}
	.row {
		display: flex;
		align-items: center;
		gap: 10px;
		margin-top: 6px;
	}
	.time {
		font-size: 12px;
		color: rgb(255 255 255 / 0.72);
		font-variant-numeric: tabular-nums;
	}
	.row .icon-btn.sm:last-child { margin-left: auto; }
</style>
