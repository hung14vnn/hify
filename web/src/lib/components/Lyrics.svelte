<script lang="ts">
	import { onMount } from "svelte";
	import { getLyrics } from "../api";
	import { getPlayer } from "../player.svelte";
	import { artistName } from "../format";
	import type { Lyrics, Song } from "../types";
	import WordSyncedLyrics from "./WordSyncedLyrics.svelte";

	const player = getPlayer();
	let {
		visible = true,
		onavailability = () => {},
	}: { visible?: boolean; onavailability?: (has: boolean) => void } = $props();
	// undefined while pending, null when the server has no lyrics for this track.
	let lyrics = $state<Lyrics | null>();
	let container: HTMLDivElement | undefined = $state();
	let userScrolledAt = 0;
	/** null = still trying am-lyrics, true = showing it, false = use the server's lyrics. */
	let wordSynced = $state<boolean | null>(null);
	/** True while actual lyric content is on screen (drives the player's auto-hide). */
	const available = $derived(wordSynced === true || !!lyrics?.lines.length);
	const showFallback = $derived(wordSynced === false || (wordSynced === null && lyrics !== undefined));
	let pageVisible = $state(true);
	const activePanel = $derived(visible && pageVisible);
	onMount(() => {
		const update = () => (pageVisible = !document.hidden);
		update();
		document.addEventListener("visibilitychange", update);
		return () => document.removeEventListener("visibilitychange", update);
	});
	// While a karaoke version plays, the lyrics are still the original's (and don't
	// reload when it swaps in).
	let song = $state.raw<Song | null>(null);
	$effect(() => {
		const current = player.lyricsSong;
		if (activePanel) song = current ?? null;
		else if (song?.id !== current?.id) song = null;
	});

	// Give quick word lyrics first choice, then request server lyrics once for this track.
	let fallbackSong = $state.raw<Song | null>(null);
	const songId = $derived(song?.id);
	// The backend encodes Spotify tracks as `st-<22-char Spotify id>` (api/models.py).
	// Passing it to am-lyrics skips its Spotify token fetch + /search + ISRC lookup.
	const spotifyId = $derived(
		song?.id?.startsWith("st-") && /^[A-Za-z0-9]{22}$/.test(song.id.slice(3))
			? song.id.slice(3)
			: ""
	);
	$effect(() => {
		void songId;
		lyrics = undefined;
		wordSynced = null;
		fallbackSong = null;
	});

	$effect(() => {
		if (visible) onavailability(available);
	});

	$effect(() => {
		const track = song;
		if (!activePanel || !track || wordSynced === true || fallbackSong) return;
		if (wordSynced === false) {
			fallbackSong = track;
			return;
		}
		const timer = setTimeout(() => (fallbackSong = track), 1000);
		return () => clearTimeout(timer);
	});

	$effect(() => {
		if (!fallbackSong) return;
		let cancelled = false;
		getLyrics(fallbackSong).then((l) => {
			if (cancelled) return;
			lyrics = l;
		});
		return () => (cancelled = true);
	});

	const active = $derived.by(() => {
		if (!activePanel || !showFallback || !lyrics?.synced) return -1;
		const ms = player.currentTime * 1000 + 250;
		let idx = -1;
		for (let i = 0; i < lyrics.lines.length; i++) {
			if ((lyrics.lines[i].start ?? 0) <= ms) idx = i;
			else break;
		}
		return idx;
	});

	$effect(() => {
		// Hidden behind the queue: no scrolling work. Re-runs on reveal and re-centres
		// the current line, which is what you want after coming back.
		if (!visible || active < 0 || !container) return;
		// Don't yank the view while the user is reading ahead.
		if (Date.now() - userScrolledAt < 3000) return;
		const el = container.querySelector<HTMLElement>(`[data-i="${active}"]`);
		if (!el) return;
		container.scrollTo({
			top: el.offsetTop - container.clientHeight * 0.3,
			behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
		});
	});
</script>

<div class="lyrics-root">
	{#if song && wordSynced !== false}
		{#key song.id}
			<div class="word-synced" hidden={showFallback}>
				<WordSyncedLyrics
					title={song.title}
					artist={artistName(song)}
					album={song.album ?? ""}
					durationSeconds={(player.karaoke ? song.duration : 0) ||
						player.duration ||
						song.duration ||
						0}
					currentTimeSeconds={player.currentTime}
					isPlaying={player.playing && !player.buffering}
					active={activePanel}
					isrc={song.isrc?.[0] ?? ""}
					spotifyId={spotifyId}
					onseek={(s) => player.seek(s)}
					onunavailable={() => (wordSynced = false)}
					onavailable={() => (wordSynced = true)}
					maxFps={15}
				/>
			</div>
		{/key}
	{/if}
	{#if !song || showFallback}
		<div
			class="lyrics"
			role="region"
			aria-label="Lyrics"
			bind:this={container}
			onwheel={() => (userScrolledAt = Date.now())}
			ontouchmove={() => (userScrolledAt = Date.now())}
		>
			{#if song && lyrics === undefined}
				<p class="status">Loading lyrics…</p>
			{:else if !lyrics?.lines.length}
				<p class="status">Lyrics aren’t available for this song.</p>
			{:else if lyrics.synced}
				{#each lyrics.lines as line, i}
					<button
						class="line synced"
						class:active={i === active}
						class:past={i < active}
						data-i={i}
						onclick={() => {
							userScrolledAt = 0;
							player.seek((line.start ?? 0) / 1000);
						}}
					>
						{line.value || "♪"}
					</button>
				{/each}
				<div class="spacer"></div>
			{:else}
				{#each lyrics.lines as line}
					<p class="line plain">{line.value || " "}</p>
				{/each}
			{/if}
		</div>
	{/if}
</div>

<style>
	.lyrics-root {
		position: relative;
		height: 100%;
		min-height: 0;
	}
	.word-synced {
		height: 100%;
		min-height: 0;
	}
	.lyrics {
		height: 100%;
		overflow-y: auto;
		padding: 30vh 8px 0;
		scrollbar-width: none;
		mask-image: linear-gradient(
			to bottom,
			transparent,
			#000 12%,
			#000 80%,
			transparent
		);
		-webkit-mask-image: linear-gradient(
			to bottom,
			transparent,
			#000 12%,
			#000 80%,
			transparent
		);
	}
	.lyrics::-webkit-scrollbar {
		display: none;
	}
	.status {
		color: rgb(255 255 255 / 0.6);
		font-size: 20px;
		font-weight: 600;
		text-align: left;
	}
	.line {
		display: block;
		width: 100%;
		text-align: left;
		font-size: clamp(24px, 3.2vw, 38px);
		font-weight: 700;
		line-height: 1.22;
		letter-spacing: -0.015em;
		padding: 10px 12px;
		margin: 0;
		border-radius: 12px;
		color: rgb(255 255 255 / 0.32);
		transition:
			color 0.35s ease,
			transform 0.35s ease;
		transform-origin: left center;
	}
	/* Dim instead of blur(): filter on every line re-rasterises text each frame. */
	.synced {
		color: rgb(255 255 255 / 0.24);
	}
	.synced.past {
		color: rgb(255 255 255 / 0.32);
	}
	.synced.active {
		color: #fff;
		transform: scale(1.025);
		text-shadow: 0 0 22px rgb(255 255 255 / 0.5);
	}
	.synced:hover {
		background: rgb(255 255 255 / 0.08);
	}
	.plain {
		font-size: clamp(20px, 2.4vw, 28px);
		color: rgb(255 255 255 / 0.85);
		padding: 2px 12px;
	}
	.spacer {
		height: 50vh;
	}
	@media (max-width: 899px) {
		.status {
			font-size: 18px;
			font-weight: 500;
		}
		.line {
			font-size: 26px;
			font-weight: 600;
			padding: 8px 10px;
		}
		.plain {
			font-size: 24px;
			font-weight: 500;
		}
	}
	@media (prefers-color-scheme: light) {
		:global(.np:not(.video-on)) .status {
			color: var(--np-ink-2, rgb(60 60 67 / 0.62));
		}
		:global(.np:not(.video-on)) .line {
			color: color-mix(in oklab, var(--np-ink, #1d1d1f) 52%, transparent);
		}
		:global(.np:not(.video-on)) .synced {
			color: color-mix(in oklab, var(--np-ink, #1d1d1f) 42%, transparent);
		}
		:global(.np:not(.video-on)) .synced.past {
			color: color-mix(in oklab, var(--np-ink, #1d1d1f) 52%, transparent);
		}
		:global(.np:not(.video-on)) .synced.active {
			color: var(--np-ink, #1d1d1f);
			text-shadow: none;
		}
		:global(.np:not(.video-on)) .synced:hover {
			background: var(--np-hover, rgb(0 0 0 / 0.05));
		}
		:global(.np:not(.video-on)) .plain {
			color: color-mix(in oklab, var(--np-ink, #1d1d1f) 86%, transparent);
		}
	}
</style>
