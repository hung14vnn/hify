<script lang="ts">
	// Liked songs: the Songs row in Library opens only the starred tracks.
	import { SvelteSet } from 'svelte/reactivity';
	import { cachedNow, getSession, getStarred } from '../api';
	import ErrorState from '../components/ErrorState.svelte';
	import Icon from '../components/Icon.svelte';
	import SortMenu from '../components/SortMenu.svelte';
	import TrackList from '../components/TrackList.svelte';
	import { downloadAll } from '../menus';
	import { listOfflineTrackMetadata } from '../offline';
	import { getPlayer } from '../player.svelte';
	import { router } from '../router.svelte';
	import type { Song } from '../types';
	import { ui } from '../ui.svelte';

	const player = getPlayer();
	const load = () =>
		cachedNow('library:starred', getStarred, { fresh: 0, refresh: (s) => (data = s) });
	let data = $state(load());

	type SortKey = 'added' | 'title' | 'artist' | 'album';
	let query = $state('');
	// Debounce the heavy filter/sort work: the input itself stays responsive
	// because it is bound to `query`, only the result list waits.
	let debouncedQuery = $state('');
	$effect(() => {
		const value = query;
		const timer = setTimeout(() => (debouncedQuery = value), 180);
		return () => clearTimeout(timer);
	});
	let sort = $state<SortKey>('added');
	let sortDir = $state<'asc' | 'desc'>('desc');
	let downloadedIds = $state(new Set<string>());
	let selecting = $state(false);
	let selected = new SvelteSet<string>();
	let saving = $state(false);

	const username = getSession()?.username;
	if (username) {
		listOfflineTrackMetadata(username).then(
			(tracks) => (downloadedIds = new Set(tracks.map((track) => track.trackId)))
		);
	}

	function blockedByDownload(song: Song): boolean {
		if (!downloadedIds.has(song.id)) return false;
		ui.showToast('Already downloaded');
		return true;
	}

	function startSelection(song: Song) {
		// Holding an offline row shouldn't open a selection that can't include it.
		if (blockedByDownload(song)) return;
		selecting = true;
		selected.clear();
		selected.add(song.id);
	}

	function toggleSelect() {
		selecting = !selecting;
		if (!selecting) selected.clear();
	}

	function toggleSong(song: Song) {
		if (selected.has(song.id)) selected.delete(song.id);
		else if (!blockedByDownload(song)) selected.add(song.id);
	}

	function toggleAll(selectableSongs: Song[], allSelected: boolean) {
		// "Deselect All" clears selections the filter is hiding too.
		if (allSelected) selected.clear();
		else selectableSongs.forEach((song) => selected.add(song.id));
	}

	async function downloadSelected(allSongs: Song[]) {
		const picks = allSongs.filter((song) => selected.has(song.id));
		if (saving || !picks.length) return;
		saving = true;
		try {
			await downloadAll(picks);
			const user = getSession()?.username;
			if (user) {
				const offline = await listOfflineTrackMetadata(user);
				downloadedIds = new Set(offline.map((track) => track.trackId));
			}
			selecting = false;
			selected.clear();
		} finally {
			saving = false;
		}
	}

	function fold(value: string): string {
		return value
			.normalize('NFD')
			.replace(/[\u0300-\u036f]/g, '')
			.toLowerCase()
			.replace(/[^\p{L}\p{N}]+/gu, ' ')
			.trim();
	}

	function editDistance(a: string, b: string): number {
		const previous = Array.from({ length: b.length + 1 }, (_, i) => i);
		for (let i = 1; i <= a.length; i++) {
			let diagonal = previous[0];
			previous[0] = i;
			for (let j = 1; j <= b.length; j++) {
				const old = previous[j];
				previous[j] =
					a[i - 1] === b[j - 1]
						? diagonal
						: 1 + Math.min(diagonal, previous[j], previous[j - 1]);
				diagonal = old;
			}
		}
		return previous[b.length];
	}

	const foldedText = new WeakMap<Song, string>();
	function searchText(song: Song): string {
		let text = foldedText.get(song);
		if (text === undefined) {
			text = fold(`${song.title} ${song.artist ?? ''} ${song.album ?? ''}`);
			foldedText.set(song, text);
		}
		return text;
	}

	const foldedFields = new WeakMap<Song, string[]>();
	const distanceCache = new Map<string, number>();
	function fieldsOf(song: Song): string[] {
		let fields = foldedFields.get(song);
		if (!fields) {
			fields = [song.title, song.artist, song.album]
				.filter(Boolean)
				.map((value) => fold(value ?? ''));
			foldedFields.set(song, fields);
		}
		return fields;
	}

	function fuzzyMatch(song: Song, term: string): boolean {
		const fieldWords = fieldsOf(song).flatMap((value) => value.split(' '));
		const queryWords = term.split(' ').filter(Boolean);
		if (!queryWords.length || !fieldWords.length) return false;
		const score =
			queryWords.reduce((total, word) => {
				const best = Math.max(
					...fieldWords.map((candidate) => {
						const key = `${word}\u0000${candidate}`;
						let similarity = distanceCache.get(key);
						if (similarity === undefined) {
							const distance = editDistance(word, candidate);
							similarity = 1 - distance / Math.max(word.length, candidate.length);
							if (distanceCache.size > 20_000) distanceCache.clear();
							distanceCache.set(key, similarity);
						}
						return similarity;
					})
				);
				return total + best;
			}, 0) / queryWords.length;
		const threshold = term.replaceAll(' ', '').length <= 4 ? 0.8 : 0.68;
		return score >= threshold;
	}

	// Sorting thousands of liked songs on every keystroke (or every unrelated
	// re-render) was the main cause of typing lag. Cache by source identity +
	// sort settings; typing only reuses the same sorted array.
	let sortedCache: {
		source: Song[];
		sort: SortKey;
		dir: 'asc' | 'desc';
		value: Song[];
	} | null = null;

	function sortedSongs(songs: Song[]): Song[] {
		if (
			sortedCache &&
			sortedCache.source === songs &&
			sortedCache.sort === sort &&
			sortedCache.dir === sortDir
		)
			return sortedCache.value;
		const sorted = [...songs].sort((a, b) => {
			let order = 0;
			if (sort === 'artist') order = (a.artist ?? '').localeCompare(b.artist ?? '');
			else if (sort === 'album') order = (a.album ?? '').localeCompare(b.album ?? '');
			else if (sort === 'added')
				order = String(a.starred ?? '').localeCompare(String(b.starred ?? ''));
			else order = a.title.localeCompare(b.title);
			return sortDir === 'asc' ? order : -order;
		});
		sortedCache = { source: songs, sort, dir: sortDir, value: sorted };
		return sorted;
	}

	function view(songs: Song[]): Song[] {
		const sorted = sortedSongs(songs);
		const term = fold(debouncedQuery);
		if (!term) return sorted;
		const exact = sorted.filter((song) => searchText(song).includes(term));
		return exact.length ? exact : sorted.filter((song) => fuzzyMatch(song, term));
	}
</script>

<div class="page">
	<div class="head">
		<button class="back" onclick={() => router.go('/library')}>
			<Icon name="chevronLeft" size={18} />Library
		</button>
		<div class="head-right">
			<div class="head-tools" class:faded={selecting} inert={selecting}>
				<SortMenu
					value={sort}
					options={[
						{ value: 'added', label: 'Recently Added' },
						{ value: 'title', label: 'Title' },
						{ value: 'artist', label: 'Artist' },
						{ value: 'album', label: 'Album' }
					]}
					direction={sortDir}
					ondirection={(direction) => (sortDir = direction)}
					onchange={(value) => {
						sort = value as SortKey;
						sortDir = value === 'added' ? 'desc' : 'asc';
					}}
				/>
			</div>
			<button class="select-btn" class:shown={selecting} inert={!selecting} onclick={toggleSelect}>
				Done
			</button>
		</div>
	</div>
	<h1 class="page-title">Songs</h1>
	<div class="tools">
		<label class="search">
			<Icon name="search" size={16} />
			<input
				type="search"
				placeholder="Search liked songs…"
				aria-label="Search liked songs"
				bind:value={query}
			/>
		</label>
	</div>

	{#await data}
		<div class="spinner"></div>
	{:then s}
		{@const songs = view(s.songs)}
		{@const selectedSongs = s.songs.filter((song) => selected.has(song.id))}
		{@const selectableSongs = songs.filter((song) => !downloadedIds.has(song.id))}
		{@const allSelected =
			selectableSongs.length > 0 && selectableSongs.every((song) => selected.has(song.id))}
		{#if songs.length || selecting}
			<div class="actions">
				{#if selecting}
					<button
						class="btn"
						disabled={!selectedSongs.length || saving}
						onclick={() => downloadSelected(s.songs)}
					>
						<Icon name="download" size={16} />{selectedSongs.length
							? `Download ${selectedSongs.length}`
							: 'Download'}
					</button>
					<button
						class="btn secondary"
						disabled={!selectableSongs.length}
						onclick={() => toggleAll(selectableSongs, allSelected)}
					>
						{allSelected ? 'Deselect All' : 'Select All'}
					</button>
				{:else}
					<button class="btn secondary" onclick={() => player.playList(songs)}>
						<Icon name="play" size={14} />Play
					</button>
					<button
						class="btn secondary"
						onclick={() => player.playList(songs, 0, { shuffle: true })}
					>
						<Icon name="shuffle" size={14} />Shuffle
					</button>
				{/if}
			</div>
		{/if}
		{#if !s.songs.length}
			<div class="empty-state">
				<Icon name="note" size={44} />
				<h3>No liked songs yet</h3>
				<p>Tap the heart on songs you love and they appear here.</p>
			</div>
		{:else if !songs.length}
			<div class="empty-state">
				<Icon name="search" size={44} />
				<h3>No songs match</h3>
				<p>Try a different title, artist or album.</p>
				<button class="btn secondary" onclick={() => (query = '')}>Clear search</button>
			</div>
		{:else}
			<div class="pad">
				<TrackList
					songs={songs}
					showLove={false}
					{downloadedIds}
					selectionMode={selecting}
					selectedIds={selected}
					onselect={toggleSong}
					onhold={startSelection}
				/>
			</div>
		{/if}
	{:catch error}
		<ErrorState {error} retry={() => (data = load())} />
	{/await}
</div>

<style>
	.head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 12px;
		padding: 0 var(--gutter);
		margin-bottom: 8px;
	}
	/* Both header controls share one grid cell, so swapping them never moves the header. */
	.head-right {
		display: grid;
		align-items: center;
		justify-items: end;
		margin-left: auto;
	}
	.head-right > * {
		grid-area: 1 / 1;
	}
	.head-tools {
		display: flex;
		align-items: center;
		transition:
			opacity 0.16s ease,
			transform 0.16s ease;
	}
	.head-tools.faded {
		opacity: 0;
		transform: scale(0.96);
		pointer-events: none;
	}
	.select-btn {
		display: inline-flex;
		align-items: center;
		height: 32px;
		padding: 0 2px;
		color: var(--accent);
		font-size: 15px;
		font-weight: 600;
		white-space: nowrap;
		opacity: 0;
		transform: scale(0.96);
		pointer-events: none;
		transition:
			opacity 0.16s ease,
			transform 0.16s ease;
	}
	.select-btn.shown {
		opacity: 1;
		transform: none;
		pointer-events: auto;
	}
	@media (prefers-reduced-motion: reduce) {
		.head-tools,
		.select-btn {
			transition: none;
		}
	}
	.back {
		display: inline-flex;
		align-items: center;
		gap: 2px;
		color: var(--accent);
		font-size: 14px;
		white-space: nowrap;
	}
	.actions {
		display: flex;
		gap: 10px;
		margin: 0 var(--gutter) 16px;
	}
	.actions .btn {
		flex: 1;
		min-width: 0;
		height: 34px;
		padding: 0 12px;
		font-size: 14px;
		justify-content: center;
	}
	.tools {
		display: flex;
		align-items: center;
		margin: 0 var(--gutter) 14px;
	}
	.search {
		flex: 1;
		min-width: 0;
		display: flex;
		align-items: center;
		gap: 8px;
		padding: 8px 10px;
		color: var(--text-2);
		background: var(--fill);
		border-radius: 9px;
	}
	.search :global(svg) {
		flex-shrink: 0;
	}
	.search input {
		min-width: 0;
		width: 100%;
		border: 0;
		outline: 0;
		background: none;
		color: var(--text);
		font: inherit;
	}
	.search input::placeholder {
		color: var(--text-3);
	}
	.empty-state .btn {
		margin-top: 8px;
	}
</style>
