import { SvelteSet } from 'svelte/reactivity';
import { addToPlaylist, cached, createPlaylist, getPlaylists, getSession, getStarred, getUser, PLAYLIST_SUMMARIES, rememberUsername, setStarred, type UserInfo } from './api';
import type { Album, Artist, Playlist, Song } from './types';

export interface MenuItem {
	label: string;
	icon?: string;
	danger?: boolean;
	action: () => void;
}

export type LibraryRemoval =
	| { kind: 'track'; song: Song }
	| { kind: 'album'; album: Album };

class UI {
	/** Full-screen Now Playing sheet. */
	nowPlaying = $state(false);
	/** Side panel next to the Now Playing art (desktop) or replacing it (mobile). */
	panel = $state<'lyrics' | 'queue' | null>(null);
	menu = $state<{ x: number; y: number; items: MenuItem[] } | null>(null);
	toast = $state<string | null>(null);
	updateAvailable = $state(false);
	updateDismissed = $state(false);
	sleepTimerPicker = $state(false);
	playlistPicker = $state<Song[] | null>(null);
	/** Library item waiting for the user to confirm its removal (see Overlays). */
	removal = $state<LibraryRemoval | null>(null);
	/** Removed from the library this session: lists hide them without refetching. */
	removedSongs = new SvelteSet<string>();
	removedAlbums = new SvelteSet<string>();
	playlists = $state<Playlist[]>([]);
	/** Optimistic love state keyed by id, layered over what the server returned. */
	loved = $state<Record<string, boolean>>({});
	/**
	 * Every starred song/album/artist id (from getStarred2). Only that endpoint sets
	 * `starred` on items: songs from albums, search, playlists or a restored queue
	 * come without it, so Now Playing showed an empty star for a liked song.
	 */
	starredIds = new SvelteSet<string>();
	private starredLoaded = false;
	me = $state<UserInfo | null>(null);

	private toastTimer: ReturnType<typeof setTimeout> | undefined;

	openNowPlaying() {
		if (this.nowPlaying) return;
		history.pushState({ ...history.state, nowPlaying: true }, '', location.href);
		this.nowPlaying = true;
	}

	closeNowPlaying(fromHistory = false) {
		if (!this.nowPlaying) return;
		this.nowPlaying = false;
		this.panel = null;
		if (!fromHistory && history.state?.nowPlaying) history.back();
	}

	showToast(message: string) {
		this.toast = message;
		clearTimeout(this.toastTimer);
		this.toastTimer = setTimeout(() => (this.toast = null), 2200);
	}

	async openMenu(event: MouseEvent, itemsPromise: Promise<MenuItem[]> | MenuItem[]) {
		event.preventDefault();
		event.stopPropagation();
		const target = event.currentTarget as HTMLElement | null;
		const r = target?.getBoundingClientRect();
		const clientX = event.clientX;
		const clientY = event.clientY;
		
		const items = await itemsPromise;

		// Keyboard/tap activations have no pointer position; anchor to the button.
		if (clientX === 0 && clientY === 0 && r) {
			this.menu = { x: r.right, y: r.bottom, items };
		} else {
			this.menu = { x: clientX, y: clientY, items };
		}
	}

	togglePanel(panel: 'lyrics' | 'queue') {
		this.panel = this.panel === panel ? null : panel;
		this.openNowPlaying();
	}

	/** Same gates as the web UI: tracks for admin/trusted, whole albums for admin. */
	get canRemoveTracks() {
		const role = this.me?.role;
		return role ? role === 'admin' || role === 'trusted' : !!this.me?.adminRole;
	}

	get canRemoveAlbums() {
		const role = this.me?.role;
		return role ? role === 'admin' : !!this.me?.adminRole;
	}

	isLoved(item: { id: string; starred?: string }) {
		return this.loved[item.id] ?? (this.starredIds.has(item.id) || (!this.starredLoaded && !!item.starred));
	}

	resetLibrary() {
		this.me = null;
		this.playlists = [];
		this.loved = {};
		this.starredIds.clear();
		this.starredLoaded = false;
	}

	async refreshStarred() {
		const owner = getSession();
		const apply = (s: Awaited<ReturnType<typeof getStarred>>) => {
			if (owner !== getSession()) return;
			this.starredIds.clear();
			for (const item of [...s.songs, ...s.albums, ...s.artists]) this.starredIds.add(item.id);
			this.starredLoaded = true;
		};
		try {
			// Same key as the Songs view, so both share one cached copy.
			apply(await cached('library:starred', getStarred, { fresh: 0, refresh: apply }));
		} catch {
			/* items still carry their own `starred` flag */
		}
	}

	async toggleLove(kind: 'song' | 'album' | 'artist', item: Song | Album | Artist) {
		const owner = getSession();
		const next = !this.isLoved(item);
		this.loved[item.id] = next;
		try {
			await setStarred(kind, item.id, next);
			if (owner !== getSession()) return;
			if (next) this.starredIds.add(item.id);
			else this.starredIds.delete(item.id);
			this.showToast(next ? 'Added to Favorites' : 'Removed from Favorites');
		} catch {
			if (owner !== getSession()) return;
			this.loved[item.id] = !next;
			this.showToast('Couldn’t update Favorites');
		}
	}

	async loadMe() {
		const owner = getSession();
		try {
			const me = await getUser();
			if (owner !== getSession()) return;
			this.me = me;
			// Sessions signed in before usernames were kept: offline storage needs one.
			rememberUsername(me?.username);
		} catch {
			/* profile info is non-essential */
		}
	}

	async refreshPlaylists() {
		const owner = getSession();
		const apply = (playlists: Playlist[]) => {
			if (owner === getSession()) this.playlists = playlists;
		};
		try {
			apply(await cached(PLAYLIST_SUMMARIES, getPlaylists, { fresh: 0, refresh: apply }));
		} catch {
			/* keep previous list */
		}
	}

	async addSongsToPlaylist(playlist: Playlist, songs: Song[]) {
		const owner = getSession();
		try {
			await addToPlaylist(playlist.id, songs);
			if (owner !== getSession()) return;
			this.showToast(`Added to “${playlist.name}”`);
			this.refreshPlaylists();
		} catch {
			if (owner !== getSession()) return;
			this.showToast('Couldn’t add to playlist');
		}
	}

	async createPlaylistWith(name: string, songs: Song[]) {
		const owner = getSession();
		try {
			await createPlaylist(
				name,
				songs.map((s) => s.id)
			);
			if (owner !== getSession()) return;
			this.showToast(`Created “${name}”`);
			await this.refreshPlaylists();
		} catch {
			if (owner !== getSession()) return;
			this.showToast('Couldn’t create playlist');
		}
	}
}

export const ui = new UI();
