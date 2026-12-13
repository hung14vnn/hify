<script lang="ts">
	import { smartDiscover } from "../discover.svelte";
	import { artistName } from "../format";
	import { fadeOnly, queueItem } from "../motion";
	import { getPlayer } from "../player.svelte";
	import { audioSettings } from "../playback/audioSettings.svelte";
	import Artwork from "./Artwork.svelte";
	import Icon from "./Icon.svelte";
	import { onDestroy, onMount, tick } from "svelte";

	const player = getPlayer();
	let {
		visible = true,
		oncontrols,
	}: { visible?: boolean; oncontrols?: (visible: boolean) => void } = $props();
	/** Older history is rarely wanted, and every row is an image plus handlers. */
	const HISTORY_LIMIT = 50;
	const PAGE_SIZE = 24;
	let upcomingLimit = $state(PAGE_SIZE);
	const historyOffset = $derived(Math.max(0, player.index - HISTORY_LIMIT));
	const nextIndex = $derived(player.index + 1);
	const upcomingCount = $derived(player.queue.length - nextIndex);
	const shownHistory = $derived(queueRows(historyOffset, Math.max(0, player.index)));
	const shownUpcoming = $derived(queueRows(nextIndex, nextIndex + upcomingLimit));

	function queueRows(start: number, end: number) {
		// A song can appear more than once, including the same object from a playlist.
		const occurrences = new Map<string, number>();
		return player.queue.slice(start, end).map((song) => {
			const occurrence = occurrences.get(song.id) ?? 0;
			occurrences.set(song.id, occurrence + 1);
			return { song, key: `${song.id}#${occurrence}` };
		});
	}
	/** Native row dragging is a mouse affordance; on touch it just adds work per row. */
	let finePointer = $state(false);
	let queueContent = $state<HTMLDivElement>();
	let listEl = $state<HTMLOListElement | null>(null);
	let playingNextHeader: HTMLElement;
	let moreButton = $state<HTMLButtonElement>();
	let lastScrollTop = 0;
	let scrollAccum = 0;
	let ignoreScrollUntil = 0;
	let dragFrom = $state<number | null>(null);
	let dragOver = $state<number | null>(null);
	let animateQueueChanges = $state(false);
	const clearRowTops = new WeakMap<HTMLElement, number>();
	let touchDrag = $state<{ pointerId: number; from: number } | null>(null);
	let dragFrame = 0;
	let dragX = 0;
	let dragY = 0;
	const reducedMotion =
		typeof matchMedia === "function" ? matchMedia("(prefers-reduced-motion: reduce)") : null;

	const rows = new Set<HTMLElement>();
	const visibleRows = new Set<HTMLElement>();
	let rowObserver: IntersectionObserver | undefined;

	function trackRow(row: HTMLElement) {
		rows.add(row);
		rowObserver?.observe(row);
		return () => {
			rowObserver?.unobserve(row);
			visibleRows.delete(row);
			rows.delete(row);
		};
	}

	$effect(() => {
		if (!visible || !queueContent || typeof IntersectionObserver === "undefined") return;
		const observer = new IntersectionObserver((entries) => {
			if (rowObserver !== observer) return;
			for (const entry of entries) {
				const row = entry.target as HTMLElement;
				if (entry.isIntersecting && rows.has(row)) visibleRows.add(row);
				else visibleRows.delete(row);
			}
		}, { root: queueContent });
		rowObserver = observer;
		for (const row of rows) observer.observe(row);
		return () => {
			observer.disconnect();
			rowObserver = undefined;
			visibleRows.clear();
		};
	});

	function queueOutro(row: HTMLElement, options: Parameters<typeof queueItem>[1]) {
		// Svelte may reuse a keyed row if it is added back during its exit.
		return () => {
			const top = clearRowTops.get(row);
			clearRowTops.delete(row);
			if (top !== undefined) row.style.top = `${top}px`;
			else if (row.style.top) row.style.removeProperty("top");
			if (!visible || !visibleRows.has(row) || !animateQueueChanges) return { duration: 0 };
			return queueItem(row, top === undefined ? options : { direction: 1, duration: 220, delay: 0 });
		};
	}

	async function withVisibleFlip(mutate: () => void) {
		const first = new Map<HTMLElement, DOMRect>();
		if (visible && !reducedMotion?.matches) {
			for (const row of visibleRows) {
				if (!row.inert) first.set(row, row.getBoundingClientRect());
			}
		}

		mutate();
		if (!first.size) return;
		await tick();

		for (const [row, box] of first) {
			if (!visible || !row.isConnected || row.inert) continue;
			const now = row.getBoundingClientRect();
			const dx = box.left - now.left;
			const dy = box.top - now.top;
			if (Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5) continue;
			row.animate(
				[
					{ transform: `translate3d(${dx}px, ${dy}px, 0)` },
					{ transform: "translate3d(0, 0, 0)" },
				],
				{ duration: 240, easing: "cubic-bezier(0.22, 1, 0.36, 1)" },
			);
		}
	}

	function scrollToPlayingNext(behavior: ScrollBehavior = "smooth") {
		if (!queueContent || !playingNextHeader) return;
		ignoreScrollUntil = performance.now() + 600;
		queueContent.scrollTo({
			top: playingNextHeader.offsetTop - queueContent.offsetTop,
			behavior: reducedMotion?.matches ? "instant" : behavior,
		});
	}

	function showMore() {
		upcomingLimit = Math.min(upcomingCount, upcomingLimit + PAGE_SIZE);
	}

	async function showMoreAndFocus() {
		const firstNewIndex = nextIndex + upcomingLimit;
		showMore();
		await tick();
		listEl?.querySelector<HTMLButtonElement>(
			`[data-queue-index="${firstNewIndex}"] .item`,
		)?.focus();
	}

	/** Scrolling down the queue hides the player controls; scrolling up (or reaching
	 * the top) brings them back, like the iOS queue sheet. */
	// scrollHeight/clientHeight are layout reads; at most one pass per frame.
	let scrollFrame = 0;
	function handleScroll() {
		if (!queueContent || scrollFrame) return;
		scrollFrame = requestAnimationFrame(() => {
			scrollFrame = 0;
			applyScroll();
		});
	}

	function applyScroll() {
		if (!queueContent) return;
		const top = queueContent.scrollTop;
		if (visible && upcomingLimit < upcomingCount && top > lastScrollTop &&
			document.activeElement !== moreButton &&
			queueContent.scrollHeight - top - queueContent.clientHeight < 560) {
			showMore();
		}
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
		requestAnimationFrame(() => {
			scrollToPlayingNext("auto");
			animateQueueChanges = true;
		});
	});

	onDestroy(() => {
		if (scrollFrame) cancelAnimationFrame(scrollFrame);
		if (dragFrame) cancelAnimationFrame(dragFrame);
	});

	$effect(() => {
		const mq = window.matchMedia("(hover: hover) and (pointer: fine)");
		const update = () => (finePointer = mq.matches);
		update();
		mq.addEventListener("change", update);
		return () => mq.removeEventListener("change", update);
	});

	const rowAt = (x: number, y: number) => {
		const row = document
			.elementFromPoint(x, y)
			?.closest<HTMLElement>("li[data-queue-index]");
		const index = Number(row?.dataset.queueIndex);
		return Number.isNaN(index) ? null : index;
	};

	function moveTouchDrag(event: PointerEvent) {
		if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
		dragX = event.clientX;
		dragY = event.clientY;
		// Hit-testing forces a layout, so do it at most once per frame.
		if (dragFrame) return;
		dragFrame = requestAnimationFrame(() => {
			dragFrame = 0;
			if (!touchDrag) return;
			const next = rowAt(dragX, dragY);
			if (next !== dragOver) dragOver = next;
		});
	}

	function finishTouchDrag(event: PointerEvent) {
		if (!touchDrag || event.pointerId !== touchDrag.pointerId) return;
		if (dragFrame) {
			cancelAnimationFrame(dragFrame);
			dragFrame = 0;
		}
		const from = touchDrag.from;
		const to = rowAt(event.clientX, event.clientY);
		touchDrag = null;
		dragOver = null;
		if (to !== null && to !== from)
			void withVisibleFlip(() => player.moveUpNext(from, to));
	}

	function toggleShuffle() {
		animateQueueChanges = false;
		player.toggleShuffle();
		requestAnimationFrame(() => (animateQueueChanges = true));
	}

	function clearQueue() {
		if (!upcomingCount) return;

		// The outro takes rows out of flow. Pin just the visible rows before
		// removing the queue so each leaves from its own position.
		if (visible && !reducedMotion?.matches) {
			for (const row of visibleRows) {
				if (!row.inert && row.parentElement === listEl) clearRowTops.set(row, row.offsetTop);
			}
		}
		scrollToPlayingNext();
		upcomingLimit = PAGE_SIZE;
		player.clearUpNext();
	}

	function jumpToTrack(index: number) {
		oncontrols?.(true);
		// Jumping skips every preceding track at once. Disable the staggered
		// per-row outro so the remaining queue does not get pushed down one item
		// at a time while the skipped rows animate away.
		animateQueueChanges = false;
		upcomingLimit = PAGE_SIZE;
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
	{#if shownHistory.length}
		<section class="history" aria-label="Playback history">
			<h3>History</h3>
			<ol>
				{#each shownHistory as { song, key }, i (key)}
					{@const index = historyOffset + i}
					<li class="history-item" {@attach trackRow}>
						<button class="item" onclick={() => jumpToTrack(index)}>
							<span class="art"><Artwork id={song.coverArt} size={64} seed={song.album ?? song.title} /></span>
							<span class="text">
								<span class="title ellipsis">{song.title}</span>
								<span class="artist ellipsis">{artistName(song)}</span>
							</span>
						</button>
						<button class="remove" aria-label="Remove {song.title} from history" onclick={() => void withVisibleFlip(() => player.removeAt(index))}>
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
				<div class="now-playing-bars" class:paused={!player.playing || !visible} aria-label="Playing">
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
			{#if upcomingCount}
				<span class="queue-count" transition:fadeOnly={{ duration: 180 }}>
					{upcomingCount} {upcomingCount === 1 ? 'song' : 'songs'}
				</span>
			{/if}
		</div>
		{#if upcomingCount}
			<button class="clear" onclick={clearQueue} transition:fadeOnly={{ duration: 180 }}>
				Clear
			</button>
		{/if}
	</header>

	<div class="playing-next-body">
		{#if !upcomingCount}
			<p
				class="empty"
				in:fadeOnly={{ duration: 220, delay: 100 }}
				out:fadeOnly={{ duration: 160 }}
			>
				Nothing up next. Use “Play Next” on any song to add it here.
			</p>
		{/if}
		<ol bind:this={listEl}>
			{#each shownUpcoming as { song, key }, j (key)}
				{@const i = nextIndex + j}
				<li
					{@attach trackRow}
					data-queue-index={i}
					aria-posinset={j + 1}
					aria-setsize={upcomingCount}
					in:queueItem={{
						direction: -1,
						duration: animateQueueChanges && j < 8 ? 220 : 0,
						delay: animateQueueChanges && j < 8 ? j * 45 : 0,
					}}
					out:queueOutro={{
						direction: 1,
						duration: animateQueueChanges ? 220 : 0,
						delay: animateQueueChanges && j < 8 ? j * 45 : 0,
					}}
					draggable={finePointer}
					class:over={dragOver === i}
					ondragstart={() => (dragFrom = i)}
					ondragover={(e) => {
						e.preventDefault();
						dragOver = i;
					}}
					ondragleave={() => dragOver === i && (dragOver = null)}
					ondrop={(e) => {
						e.preventDefault();
						const from = dragFrom;
						if (from !== null && from !== i)
							void withVisibleFlip(() =>
								player.moveUpNext(from, i),
							);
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
						onclick={() =>
							void withVisibleFlip(() => player.removeAt(i))}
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
	{#if upcomingLimit < upcomingCount}
		<button bind:this={moreButton} class="clear more-songs" onclick={showMoreAndFocus}>Show more songs</button>
	{/if}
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
	.more-songs {
		align-self: center;
		margin: 8px 0;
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
		/* Long queues: skip layout/paint of rows outside the viewport. Rows are a
		   uniform 56px, so the intrinsic size is exact enough for scroll + FLIP. */
		content-visibility: auto;
		contain-intrinsic-size: auto 56px;
		display: flex;
		align-items: center;
		border-radius: 10px;
		border-top: 2px solid transparent;
	}
	/* Svelte marks an outgoing row inert for its outro. Taking it out of flow
	   immediately lets the remaining rows close the gap in the same update. */
	li[data-queue-index]:global([inert]) {
		position: absolute;
		width: 100%;
		pointer-events: none;
	}
	li.over {
		border-top-color: rgb(255 255 255 / 0.7);
	}
	/* Row hover is mouse-only: on touch it stuck on the last-tapped row. */
	@media (hover: hover) {
		li:hover {
			background: rgb(255 255 255 / 0.08);
		}
		li:hover .remove {
			opacity: 1;
		}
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
		@media (hover: hover) {
			:global(.np:not(.video-on)) li:hover {
				background: var(--np-hover, rgb(0 0 0 / 0.045));
			}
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
