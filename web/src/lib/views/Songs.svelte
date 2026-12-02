<script lang="ts">
	// Liked songs: the Songs row in Library opens only the starred tracks.
	import { cachedNow, getStarred } from '../api';
	import ErrorState from '../components/ErrorState.svelte';
	import Icon from '../components/Icon.svelte';
	import SortMenu from '../components/SortMenu.svelte';
	import TrackList from '../components/TrackList.svelte';
	import { getPlayer } from '../player.svelte';
	import { router } from '../router.svelte';
	import type { Song } from '../types';

	const player = getPlayer();
	const load = () =>
		cachedNow('library:starred', getStarred, { fresh: 0, refresh: (s) => (data = s) });
	let data = $state(load());

	type SortKey = 'added' | 'title' | 'artist' | 'album';
	let query = $state('');
	let sort = $state<SortKey>('added');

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

	function fuzzyMatch(song: Song, term: string): boolean {
		const fields = [song.title, song.artist, song.album]
			.filter(Boolean)
			.map((value) => fold(value ?? ''));
		const queryWords = term.split(' ').filter(Boolean);
		const fieldWords = fields.flatMap((value) => value.split(' '));
		if (!queryWords.length || !fieldWords.length) return false;
		const score =
			queryWords.reduce((total, word) => {
				const best = Math.max(
					...fieldWords.map((candidate) => {
						const distance = editDistance(word, candidate);
						return 1 - distance / Math.max(word.length, candidate.length);
					})
				);
				return total + best;
			}, 0) / queryWords.length;
		const threshold = term.replaceAll(' ', '').length <= 4 ? 0.8 : 0.68;
		return score >= threshold;
	}

	function view(songs: Song[]): Song[] {
		const sorted = [...songs].sort((a, b) => {
			if (sort === 'artist') return (a.artist ?? '').localeCompare(b.artist ?? '');
			if (sort === 'album') return (a.album ?? '').localeCompare(b.album ?? '');
			if (sort === 'added')
				return String(b.starred ?? '').localeCompare(String(a.starred ?? ''));
			return a.title.localeCompare(b.title);
		});
		const term = fold(query);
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
	</div>
	<div class="title-row">
		<h1 class="page-title">Songs</h1>
		{#await data then s}
			{@const songs = view(s.songs)}
			{#if songs.length}
				<div class="actions">
					<button class="btn secondary" onclick={() => player.playList(songs)}>
						<Icon name="play" size={14} />Play
					</button>
					<button
						class="btn secondary"
						onclick={() => player.playList(songs, 0, { shuffle: true })}
					>
						<Icon name="shuffle" size={14} />Shuffle
					</button>
				</div>
			{/if}
		{/await}
	</div>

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
		<SortMenu
			value={sort}
			options={[
				{ value: 'added', label: 'Recently Added' },
				{ value: 'title', label: 'Title' },
				{ value: 'artist', label: 'Artist' },
				{ value: 'album', label: 'Album' }
			]}
			onchange={(value) => (sort = value as SortKey)}
		/>
	</div>

	{#await data}
		<div class="spinner"></div>
	{:then s}
		{@const songs = view(s.songs)}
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
			<div class="pad"><TrackList songs={songs} showLove={false} /></div>
		{/if}
	{:catch error}
		<ErrorState {error} retry={() => (data = load())} />
	{/await}
</div>

<style>
	.head {
		display: flex;
		align-items: center;
		padding: 0 var(--gutter);
		margin-bottom: 8px;
	}
	.back {
		display: inline-flex;
		align-items: center;
		gap: 2px;
		color: var(--accent);
		font-size: 14px;
	}
	.title-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 12px;
		padding-right: var(--gutter);
	}
	.title-row .page-title {
		margin-bottom: 12px;
	}
	.actions {
		display: flex;
		gap: 8px;
		margin-bottom: 12px;
	}
	.actions .btn {
		min-width: 0;
		height: 28px;
		padding: 0 12px;
		font-size: 13px;
		flex: none;
	}
	.tools {
		display: flex;
		align-items: center;
		gap: 10px;
		margin: 0 var(--gutter) 16px;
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
