<script lang="ts">
	import { smartDiscover } from "../discover.svelte";
	import { artistName } from "../format";
	import { fadeOnly, queueItem } from "../motion";
	import { getPlayer } from "../player.svelte";
	import { audioSettings } from "../playback/audioSettings.svelte";
	import Artwork from "./Artwork.svelte";
	import Icon from "./Icon.svelte";
	import { flip } from "svelte/animate";
	import { onMount } from "svelte";

	const player = getPlayer();
	let { oncontrols }: { oncontrols?: (visible: boolean) => void } = $props();
	let queueContent: HTMLDivElement;
	let playingNextHeader: HTMLElement;
	let lastScrollTop = 0;
	let scrollAccum = 0;
	let ignoreScrollUntil = 0;
	let dragFrom = $state<number | null>(null);
	let dragOver = $state<number | null>(null);
	let animateQueueChanges = $state(true);
	let clearingQueue = $state(false);
	let clearTimers: ReturnType<typeof setTimeout>[] = [];
	let touchDrag = $state<{ pointerId: number; from: number } | null>(null);

	function scrollToPlayingNext(behavior: ScrollBehavior = "smooth") {
		if (!queueContent || !playingNextHeader) return;
		ignoreScrollUntil = performance.now() + 600;
		queueContent.scrollTo({
			top: playingNextHeader.offsetTop - queueContent.offsetTop,
			behavior,
		});
	}

	/** Scrolling down the queue hides the player controls; scrolling up (or reaching
	 * the top) brings them back, like the iOS queue sheet. */
	function handleScroll() {
		if (!queueContent) return;
		const top = queueContent.scrollTop;
		if (performance.now() < ignoreScrollUntil) {
			lastScrollTop = top;
			scrollAccum = 0;
			return;
		}
		const delta = top - lastScrollTop;
		lastScrollTop = top;
		if (top <= 4) {
			scrollAccum = 0;
			oncontrols?.(true);
			return;
		}
		scrollAccum += delta;
		if (scrollAccum > 24) {
			scrollAccum = 0;
			oncontrols?.(false);
		} else if (scrollAccum < -24) {
			scrollAccum = 0;
			oncontrols?.(true);
		}
	}

	onMount(() => {
		requestAnimationFrame(() => scrollToPlayingNext("auto"));
	});

	function moveTouchDrag(event: PointerEvent) {
		if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
		const row = document
			.elementFromPoint(event.clientX, event.clientY)
			?.closest<HTMLElement>("li[data-queue-index]");
		const index = Number(row?.dataset.queueIndex);
		dragOver = Number.isNaN(index) ? null : index;
	}

	function finishTouchDrag(event: PointerEvent) {
		if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
		moveTouchDrag(event);
		if (dragOver !== null && dragOver !== touchDrag.from)
			player.moveUpNext(touchDrag.from, dragOver);
		touchDrag = null;
		dragOver = null;
	}

	function toggleShuffle() {
		animateQueueChanges = false;
		player.toggleShuffle();
		requestAnimationFrame(() => (animateQueueChanges = true));
	}

	function clearQueue() {
		if (!player.upNext.length) return;

		scrollToPlayingNext();

		const count = player.upNext.length;
		clearingQueue = true;
		clearTimers.forEach((timer) => clearTimeout(timer));
		clearTimers = [];

		const animateCount = Math.min(count, 20);
		if (count > animateCount) {
			player.clearUpNext(animateCount);
		}

		// Remove from the bottom upward. Removing the whole array at once makes
		// the browser reflow every outgoing row to the first line before it can
		// play its horizontal outro.
		for (let step = animateCount - 1; step >= 0; step--) {
			const delay = (animateCount - 1 - step) * 45;
			clearTimers.push(
				setTimeout(
					() => player.removeAt(player.index + 1 + step),
					delay,
				),
			);
		}
		clearTimers.push(
			setTimeout(
				() => (clearingQueue = false),
				(animateCount - 1) * 45 + 220,
			),
		);
	}

	function jumpToTrack(index: number) {
		oncontrols?.(true);
		// Jumping skips every preceding track at once. Disable the staggered
		// per-row outro so the remaining queue does not get pushed down one item
		// at a time while the skipped rows animate away.
		animateQueueChanges = false;
		player.jumpTo(index);
		requestAnimationFrame(() => {
			animateQueueChanges = true;
			scrollToPlayingNext();
		});
	}
	const transitionMode = $derived(
		!player.webAudio || !audioSettings.crossfade
			? "Off"
			: audioSettings.autoMix
				? "AutoMix"
				: "Crossfade",
	);
</script>

<div class="queue">
	<div class="toggles controls">
		{#if player.queue.length > 0}
			<button
				class="smart-discover"
				class:discovering={smartDiscover.discovering}
				onclick={() => smartDiscover.run()}
				disabled={smartDiscover.discovering}
				aria-label="Smart Discover — add related tracks to queue"
				title="Smart Discover"
			>
				{#if smartDiscover.discovering}
					<span class="spin" aria-hidden="true"></span>
				{:else}
					<Icon name="discover" size={19} />
				{/if}
			</button>
		{/if}
		<button
			class:on={player.shuffle}
			aria-pressed={player.shuffle}
			aria-label="Shuffle"
			onclick={toggleShuffle}
		>
			<Icon name="shuffle" size={19} />
		</button>
		<button
			class:on={player.repeat !== "off"}
			aria-label="Repeat {player.repeat}"
			onclick={() => player.cycleRepeat()}
		>
			<Icon name={player.repeat === "one" ? "repeatOne" : "repeat"} size={19} />
		</button>
		<button
			class:on={transitionMode !== "Off"}
			aria-pressed={transitionMode !== "Off"}
			disabled={!player.webAudio}
			aria-label={player.webAudio
				? `Transition: ${transitionMode}`
				: "Transition — requires the Web Audio engine (Account › Playback)"}
			title={player.webAudio
				? `Transition: ${transitionMode}`
				: "Crossfade & AutoMix require the Web Audio engine"}
			onclick={() => audioSettings.cycleTransition()}
		>
			<Icon name={transitionMode === "AutoMix" ? "autoMix" : "crossfade"} size={19} />
		</button>
	</div>

	<div class="queue-content" bind:this={queueContent} onscroll={handleScroll}>
	{#if player.history.length}
		<section class="history" aria-label="Playback history">
			<h3>History</h3>
			<ol>
				{#each player.history as song, i (song)}
					<li class="history-item">
						<button class="item" onclick={() => jumpToTrack(i)}>
							<span class="art"><Artwork id={song.coverArt} size={64} seed={song.album ?? song.title} /></span>
							<span class="text">
								<span class="title ellipsis">{song.title}</span>
								<span class="artist ellipsis">{artistName(song)}</span>
							</span>
						</button>
						<button class="remove" aria-label="Remove {song.title} from history" onclick={() => player.removeAt(i)}>
							<Icon name="close" size={16} />
						</button>
					</li>
				{/each}
			</ol>
		</section>
	{/if}

	{#if player.current}
		<section class="now-playing-section" aria-label="Currently playing track">
			<h3>Now Playing</h3>
			<div class="now-playing-card">
				<div class="art-stage">
					{#key player.current.id}
						<span class="art" in:fadeOnly={{ duration: 250 }} out:fadeOnly={{ duration: 200 }}>
							<Artwork id={player.current.coverArt} size={64} seed={player.current.album ?? player.current.title} />
						</span>
					{/key}
				</div>
				<div class="text-stage">
					{#key player.current.id}
						<div class="text" in:fadeOnly={{ duration: 250 }} out:fadeOnly={{ duration: 200 }}>
							<span class="title ellipsis">{player.current.title}</span>
							<span class="artist ellipsis">{artistName(player.current)}</span>
						</div>
					{/key}
				</div>
				<div class="now-playing-bars" class:paused={!player.playing} aria-label="Playing">
					<span class="bar bar-1"></span>
					<span class="bar bar-2"></span>
					<span class="bar bar-3"></span>
				</div>
			</div>
		</section>
	{/if}

	<header bind:this={playingNextHeader}>
		<div class="header-left">
			<h3>Playing Next</h3>
			{#if player.upNext.length}
				<span class="queue-count" transition:fadeOnly={{ duration: 180 }}>
					{player.upNext.length} {player.upNext.length === 1 ? 'song' : 'songs'}
				</span>
			{/if}
		</div>
		{#if player.upNext.length}
			<button class="clear" onclick={clearQueue} transition:fadeOnly={{ duration: 180 }}>
				Clear
			</button>
		{/if}
	</header>

	<div class="playing-next-body">
		{#if !player.upNext.length}
			<p
				class="empty"
				in:fadeOnly={{ duration: 220, delay: 100 }}
				out:fadeOnly={{ duration: 160 }}
			>
				Nothing up next. Use “Play Next” on any song to add it here.
			</p>
		{/if}
		<ol>
			{#each player.upNext as song, j (song)}
				{@const i = player.index + 1 + j}
				<li
					data-queue-index={i}
					in:queueItem={{
						direction: -1,
						duration: animateQueueChanges ? 220 : 0,
						delay: animateQueueChanges ? Math.min(j, 8) * 45 : 0,
					}}
					out:queueItem={{
						direction: 1,
						duration: animateQueueChanges ? 220 : 0,
						delay: clearingQueue
							? 0
							: animateQueueChanges
								? Math.min(j, 8) * 45
								: 0,
					}}
					animate:flip={{ duration: clearingQueue ? 0 : 500 }}
					draggable="true"
					class:over={dragOver === i}
					ondragstart={() => (dragFrom = i)}
					ondragover={(e) => {
						e.preventDefault();
						dragOver = i;
					}}
					ondragleave={() => dragOver === i && (dragOver = null)}
					ondrop={(e) => {
						e.preventDefault();
						if (dragFrom !== null && dragFrom !== i)
							player.moveUpNext(dragFrom, i);
						dragFrom = dragOver = null;
					}}
					ondragend={() => (dragFrom = dragOver = null)}
				>
					<button class="item" onclick={() => jumpToTrack(i)}>
						<span class="art"
							><Artwork
								id={song.coverArt}
								size={64}
								seed={song.album ?? song.title}
							/></span
						>
						<span class="text">
							<span class="title ellipsis">{song.title}</span>
							<span class="artist ellipsis"
								>{artistName(song)}</span
							>
						</span>
					</button>
					<button
						class="remove"
						aria-label="Remove {song.title}"
						onclick={() => player.removeAt(i)}
					>
						<Icon name="close" size={16} />
					</button>
					<button
						class="drag-handle"
						aria-label="Reorder {song.title}"
						onpointerdown={(event) => {
							if (event.pointerType === "mouse") return;
							event.preventDefault();
							event.currentTarget.setPointerCapture(event.pointerId);
							touchDrag = { pointerId: event.pointerId, from: i };
							dragOver = i;
						}}
						onpointermove={moveTouchDrag}
						onpointerup={finishTouchDrag}
						onpointercancel={finishTouchDrag}
					>☰</button>
				</li>
			{/each}
		</ol>
	</div>
	</div>
</div>

<style>
	.queue {
		height: 100%;
		padding: 8px 4px 0;
		color: #fff;
		display: flex;
		flex-direction: column;
	}
	.queue-content {
		flex: 1;
		min-height: 0;
		overflow-y: auto;
		overflow-x: hidden;
		display: flex;
		flex-direction: column;
		padding-bottom: 16px;

		/* Firefox & W3C Standard: thumb color | track color */
		scrollbar-width: thin;
		scrollbar-color: rgba(255, 255, 255, 0.3) transparent;
	}
	@media (max-width: 899px) {
		.queue-content {
			/* Clear the floating playback controls + bottom fade mask in NowPlaying. */
			padding-bottom: 200px;
		}
	}
	.queue-content > :global(*) {
		flex-shrink: 0;
	}
	.history {
		flex-shrink: 0;
		padding-bottom: 10px;
	}
	.history h3 {
		padding: 0 8px 6px;
	}
	.now-playing-section {
		flex-shrink: 0;
		padding: 0 0 14px;
	}
	.now-playing-section h3 {
		padding: 0 8px 8px;
	}
	.now-playing-card {
		display: flex;
		align-items: center;
		gap: 12px;
		padding: 8px 10px;
		margin: 0 4px;
		background: rgb(255 255 255 / 0.12);
		border: 0.5px solid rgb(255 255 255 / 0.18);
		border-radius: 12px;
		box-shadow: 0 4px 16px rgb(0 0 0 / 0.2);
	}
	.art-stage {
		width: 42px;
		height: 42px;
		flex-shrink: 0;
		display: grid;
		grid-template-columns: 1fr;
		grid-template-rows: 1fr;
	}
	.art-stage > :global(*) {
		grid-area: 1 / 1;
	}
	.text-stage {
		flex: 1;
		min-width: 0;
		display: grid;
		grid-template-columns: 1fr;
		grid-template-rows: 1fr;
	}
	.text-stage > :global(*) {
		grid-area: 1 / 1;
		min-width: 0;
	}
	.now-playing-bars {
		display: flex;
		align-items: flex-end;
		gap: 2.5px;
		height: 16px;
		margin-left: auto;
		padding-right: 4px;
		flex-shrink: 0;
	}
	/* scaleY, not height: animating height re-laid out the queue every frame. */
	.now-playing-bars .bar {
		width: 3px;
		height: 16px;
		border-radius: 2px;
		background: #fff;
		transform-origin: bottom;
		animation: barBounce 1s ease-in-out infinite alternate;
	}
	.now-playing-bars .bar-1 { transform: scaleY(0.875); animation-delay: 0s; }
	.now-playing-bars .bar-2 { transform: scaleY(0.5); animation-delay: 0.2s; }
	.now-playing-bars .bar-3 { transform: scaleY(0.75); animation-delay: 0.4s; }
	@keyframes barBounce {
		0% { transform: scaleY(0.25); }
		100% { transform: scaleY(1); }
	}
	.now-playing-bars.paused .bar {
		animation-play-state: paused;
	}
	.header-left {
		display: flex;
		align-items: baseline;
		gap: 8px;
	}
	.queue-count {
		font-size: 12px;
		color: rgb(255 255 255 / 0.55);
		font-weight: 500;
	}
	header {
		display: flex;
		align-items: center;
		justify-content: space-between;
		padding: 0 8px 8px;
		min-height: 38px;
		box-sizing: border-box;
		flex-shrink: 0;
	}
	h3 {
		margin: 0;
		font-size: 17px;
		font-weight: 700;
	}
	.toggles {
		display: flex;
		gap: 8px;
	}
	.controls {
		padding: 10px 8px 12px;
		flex-shrink: 0;
	}
	.controls button {
		flex: 1;
	}
	.toggles button {
		height: 36px;
		min-width: 30px;
		padding: 0 8px;
		border-radius: 999px;
		display: grid;
		place-items: center;
		color: rgb(255 255 255 / 0.8);
		background: rgb(255 255 255 / 0.12);
		font-size: 13px;
		font-weight: 600;
	}
	.toggles button:disabled:not(.discovering) {
		opacity: 0.4;
	}
	.toggles button.on {
		background: rgb(255 255 255 / 0.85);
		color: #000;
	}
	.clear {
		height: 30px;
		padding: 0 10px;
		border-radius: 8px;
		color: rgb(255 255 255 / 0.9);
		background: rgb(255 255 255 / 0.12);
		font-size: 13px;
		font-weight: 600;
	}
	.smart-discover {
		position: relative;
	}
	.smart-discover.discovering {
		cursor: wait;
	}
	.playing-next-body {
		display: grid;
		grid-template-columns: 1fr;
		grid-template-rows: auto;
		position: relative;
	}
	.playing-next-body > :global(*) {
		grid-area: 1 / 1;
		width: 100%;
	}
	.empty {
		padding: 16px 8px;
		color: rgb(255 255 255 / 0.6);
		font-size: 14px;
		margin: 0;
	}
	ol {
		list-style: none;
		margin: 0;
		padding: 0;
	}
	li {
		display: flex;
		align-items: center;
		border-radius: 10px;
		border-top: 2px solid transparent;
	}
	li.over {
		border-top-color: rgb(255 255 255 / 0.7);
	}
	li:hover {
		background: rgb(255 255 255 / 0.08);
	}
	.item {
		flex: 1;
		min-width: 0;
		display: flex;
		align-items: center;
		gap: 12px;
		padding: 6px 8px;
		text-align: left;
		color: inherit;
	}
	.art {
		width: 42px;
		flex-shrink: 0;
		--art-radius: 5px;
	}
	.text {
		display: flex;
		flex-direction: column;
		min-width: 0;
	}
	.title {
		font-size: 14px;
		font-weight: 500;
	}
	.artist {
		font-size: 13px;
		color: rgb(255 255 255 / 0.6);
	}
	.remove {
		width: 32px;
		height: 32px;
		margin-right: 4px;
		display: grid;
		place-items: center;
		color: rgb(255 255 255 / 0.55);
		opacity: 0;
	}
	.drag-handle {
		display: none;
		width: 30px;
		height: 38px;
		padding: 0;
		color: rgb(255 255 255 / 0.5);
		font-size: 15px;
		touch-action: none;
	}
	li:hover .remove,
	.remove:focus-visible {
		opacity: 1;
	}
	@media (hover: none) {
		.remove {
			opacity: 1;
		}
		.drag-handle {
			display: grid;
			place-items: center;
		}
	}
	.spin {
		width: 14px;
		height: 14px;
		border-radius: 50%;
		border: 2px solid rgb(255 255 255 / 0.3);
		border-top-color: #fff;
		animation: spin 0.8s linear infinite;
	}
	@keyframes spin {
		to {
			transform: rotate(360deg);
		}
	}
	@media (prefers-color-scheme: light) {
		:global(.np:not(.video-on)) .queue {
			color: var(--np-ink, #1d1d1f);
		}
		:global(.np:not(.video-on)) .queue-content {
			scrollbar-color: color-mix(
					in oklab,
					var(--np-ink, #1d1d1f) 25%,
					transparent
				)
				transparent;
		}
		:global(.np:not(.video-on)) .now-playing-card {
			background: var(--np-fill, rgb(118 118 128 / 0.12));
			border-color: var(--np-border, rgb(0 0 0 / 0.08));
			box-shadow: 0 4px 14px
				color-mix(in oklab, var(--np-ink, #000) 10%, transparent);
		}
		:global(.np:not(.video-on)) .now-playing-bars .bar {
			background: var(--np-ink-accent, #1d1d1f);
		}
		:global(.np:not(.video-on)) h3,
		:global(.np:not(.video-on)) .title {
			color: var(--np-ink, #1d1d1f);
		}
		:global(.np:not(.video-on)) .queue-count,
		:global(.np:not(.video-on)) .artist,
		:global(.np:not(.video-on)) .empty,
		:global(.np:not(.video-on)) .remove,
		:global(.np:not(.video-on)) .drag-handle {
			color: var(--np-ink-2, rgb(60 60 67 / 0.62));
		}
		:global(.np:not(.video-on)) .toggles button {
			color: color-mix(in oklab, var(--np-ink, #1d1d1f) 82%, transparent);
			background: var(--np-fill, rgb(118 118 128 / 0.14));
		}
		:global(.np:not(.video-on)) .toggles button.on {
			color: #fff;
			background: var(--np-ink-accent, #1d1d1f);
		}
		:global(.np:not(.video-on)) .clear {
			color: var(--np-ink, #1d1d1f);
			background: var(--np-fill, rgb(118 118 128 / 0.12));
			border-color: var(--np-border, rgb(0 0 0 / 0.08));
		}
		:global(.np:not(.video-on)) li.over {
			border-top-color: color-mix(
				in oklab,
				var(--np-ink, #1d1d1f) 50%,
				transparent
			);
		}
		:global(.np:not(.video-on)) li:hover {
			background: var(--np-hover, rgb(0 0 0 / 0.045));
		}
		:global(.np:not(.video-on)) .spin {
			border-color: color-mix(
				in oklab,
				var(--np-ink, #1d1d1f) 25%,
				transparent
			);
			border-top-color: var(--np-ink, #1d1d1f);
		}
	}
</style>
