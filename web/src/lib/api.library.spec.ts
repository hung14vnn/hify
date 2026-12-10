import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('./player.svelte', () => ({ getPlayer: () => ({ reset: vi.fn() }) }));
vi.mock('./router.svelte', () => ({ router: { go: vi.fn() } }));

function response(body: Record<string, unknown>) {
	return Response.json({ 'subsonic-response': { status: 'ok', ...body } });
}

function delayedResponse() {
	let finish!: (value: Response) => void;
	const pending = new Promise<Response>((resolve) => (finish = resolve));
	return { pending, finish };
}

const playlists = (id: string) => ({ playlists: { playlist: [{ id, name: id }] } });

describe('shared library reads', () => {
	const fetch = vi.fn<typeof globalThis.fetch>();

	beforeEach(() => {
		vi.resetModules();
		fetch.mockReset();
		vi.stubGlobal('fetch', fetch);
		localStorage.setItem('music.session', JSON.stringify({ base: 'https://music.test', username: 'alice' }));
	});

	afterEach(() => {
		localStorage.clear();
		vi.unstubAllGlobals();
	});

	it('shares overlapping cold Home and shell reads and requests only playlist metadata', async () => {
		const api = await import('./api');
		const stars = delayedResponse();
		const lists = delayedResponse();
		fetch.mockImplementation((url) => String(url).includes('getStarred2') ? stars.pending : lists.pending);
		const homeStars = api.cachedNow('library:starred', api.getStarred, { fresh: 0 });
		const shellStars = api.cached('library:starred', api.getStarred, { fresh: 0 });
		const homeLists = api.cachedNow(api.PLAYLIST_SUMMARIES, api.getPlaylists, { fresh: 0 });
		const shellLists = api.cached(api.PLAYLIST_SUMMARIES, api.getPlaylists, { fresh: 0 });
		await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
		const urls = fetch.mock.calls.map(([url]) => new URL(String(url)));
		expect(urls.map((url) => url.pathname).sort()).toEqual(['/rest/getPlaylists', '/rest/getStarred2']);
		expect(urls.find((url) => url.pathname.endsWith('getPlaylists'))?.searchParams.get('summary')).toBe('true');
		stars.finish(response({ starred2: { song: [{ id: 's1' }] } }));
		lists.finish(response(playlists('p1')));
		const [a, b, c, d] = await Promise.all([homeStars, shellStars, homeLists, shellLists]);
		expect(a).toEqual({ songs: [{ id: 's1' }], artists: [], albums: [] });
		expect(a).toBe(b);
		expect(c).toEqual([{ id: 'p1', name: 'p1' }]);
		expect(c).toBe(d);
	});

	it('serves stale data immediately to both views and delivers one changed refresh to each', async () => {
		const api = await import('./api');
		const fresh = { fresh: 0 };
		fetch.mockResolvedValueOnce(response(playlists('old')));
		const old = await api.cached(api.PLAYLIST_SUMMARIES, api.getPlaylists, fresh);
		const next = delayedResponse();
		fetch.mockReturnValueOnce(next.pending);
		const homeRefresh = vi.fn();
		const shellRefresh = vi.fn();
		expect(api.cachedNow(api.PLAYLIST_SUMMARIES, api.getPlaylists, { ...fresh, refresh: homeRefresh })).toBe(old);
		expect(await api.cached(api.PLAYLIST_SUMMARIES, api.getPlaylists, { ...fresh, refresh: shellRefresh })).toBe(old);
		expect(fetch).toHaveBeenCalledTimes(2);
		next.finish(response(playlists('new')));
		await vi.waitFor(() => expect(homeRefresh).toHaveBeenCalledTimes(1));
		expect(shellRefresh).toHaveBeenCalledExactlyOnceWith([{ id: 'new', name: 'new' }]);
		api.markBackNavigation();
		expect(api.cachedNow(api.PLAYLIST_SUMMARIES, api.getPlaylists, fresh)).toEqual([{ id: 'new', name: 'new' }]);
		expect(fetch).toHaveBeenCalledTimes(2);
	});

	it('starts a new read after a playlist change and discards the older response', async () => {
		const api = await import('./api');
		const old = delayedResponse();
		fetch.mockReturnValueOnce(old.pending);
		const obsolete = api.cached(api.PLAYLIST_SUMMARIES, api.getPlaylists, { fresh: 0 });
		await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
		fetch.mockResolvedValueOnce(response({}));
		await api.deletePlaylist('old');
		fetch.mockResolvedValueOnce(response(playlists('new')));
		const current = await api.cached(api.PLAYLIST_SUMMARIES, api.getPlaylists, { fresh: 0 });
		old.finish(response(playlists('old')));
		await expect(obsolete).rejects.toThrow('superseded');
		api.markBackNavigation();
		expect(api.cachedNow(api.PLAYLIST_SUMMARIES, api.getPlaylists, { fresh: 0 })).toBe(current);
		expect(current).toEqual([{ id: 'new', name: 'new' }]);
		expect(fetch).toHaveBeenCalledTimes(3);
	});

	it('retries a failed favorites read and suppresses unchanged background updates', async () => {
		const api = await import('./api');
		const fresh = { fresh: 0 };
		const body = { starred2: { song: [{ id: 's1' }] } };
		fetch.mockRejectedValueOnce(new Error('offline'));
		await expect(api.cached('library:starred', api.getStarred, fresh)).rejects.toThrow('offline');
		fetch.mockResolvedValueOnce(response(body));
		const old = await api.cached('library:starred', api.getStarred, fresh);
		const refresh = vi.fn();
		fetch.mockResolvedValueOnce(response(body));
		expect(await api.cached('library:starred', api.getStarred, { ...fresh, refresh })).toBe(old);
		await new Promise((resolve) => setTimeout(resolve, 0));
		expect(refresh).not.toHaveBeenCalled();
		expect(fetch).toHaveBeenCalledTimes(3);
	});

	it('keeps pending favorites scoped to the signed-in account', async () => {
		const api = await import('./api');
		const alice = delayedResponse();
		fetch.mockReturnValueOnce(alice.pending);
		const old = api.cached('library:starred', api.getStarred, { fresh: 0 });
		await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
		api.clearSession();
		fetch.mockResolvedValueOnce(response({}));
		await api.login({ server: 'https://music.test', apiKey: 'test-account-b' });
		fetch.mockResolvedValueOnce(response({ starred2: { artist: [{ id: 'bob-artist' }] } }));
		const next = await api.cached('library:starred', api.getStarred, { fresh: 0 });
		alice.finish(response({ starred2: { artist: [{ id: 'alice-artist' }] } }));
		await expect(old).rejects.toThrow('superseded');
		expect(next.artists.map((artist) => artist.id)).toEqual(['bob-artist']);
		expect(fetch).toHaveBeenCalledTimes(3);
	});

	it('keeps the same library scope when a pending API-key session learns its username', async () => {
		localStorage.setItem('music.session', JSON.stringify({ base: 'https://music.test', apiKey: 'test-account-a' }));
		const api = await import('./api');
		const old = delayedResponse();
		fetch.mockReturnValueOnce(old.pending);
		const first = api.cached('library:starred', api.getStarred, { fresh: 0 });
		await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
		api.rememberUsername('alice');
		const second = api.cached('library:starred', api.getStarred, { fresh: 0 });
		old.finish(response({ starred2: { song: [{ id: 's1' }] } }));
		expect(await first).toBe(await second);
		expect(fetch).toHaveBeenCalledTimes(1);
		expect(api.getSession()?.username).toBe('alice');
	});

	it.each(['success', 'failure'])('discards late profile, favorites and playlists across sign-out (toggle %s)', async (outcome) => {
		const api = await import('./api');
		const { ui } = await import('./ui.svelte');
		const { auth } = await import('./session.svelte');
		const profile = delayedResponse();
		const toggled = delayedResponse();
		const lists = delayedResponse();
		const stars = delayedResponse();

		fetch.mockResolvedValueOnce(response({ starred2: { song: [{ id: 'alice-favorite' }] } }));
		await ui.refreshStarred();
		expect(ui.isLoved({ id: 'alice-favorite' })).toBe(true);
		expect(ui.isLoved({ id: 'unknown', starred: 'yes' })).toBe(false);

		fetch.mockImplementation((input) => {
			switch (new URL(String(input)).pathname.split('/').pop()) {
				case 'getUser': return profile.pending;
				case 'getStarred2': return stars.pending;
				case 'getPlaylists': return lists.pending;
				case 'star': return toggled.pending;
				case 'ping': return Promise.resolve(response({}));
				default: throw new Error('Unexpected endpoint');
			}
		});
		const pending = [
			ui.loadMe(), ui.refreshStarred(), ui.refreshPlaylists(),
			ui.toggleLove('song', { id: 'pending-star', title: 'Song' })
		];
		await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(5));
		expect(ui.isLoved({ id: 'pending-star' })).toBe(true);
		auth.signOut();
		await api.login({ server: 'https://music.test', apiKey: 'test-account-b' });
		const bob = api.getSession();
		profile.finish(response({ user: { username: 'alice', adminRole: true } }));
		lists.finish(response(playlists('alice-list')));
		stars.finish(response({ starred2: { song: [{ id: 'late-favorite' }] } }));
		toggled.finish(response(outcome === 'success' ? {} : { status: 'failed', error: { code: 50 } }));
		await Promise.all(pending);
		expect(bob?.username).toBeUndefined();
		expect(ui.me).toBeNull();
		expect(ui.playlists).toEqual([]);
		expect(ui.loved).toEqual({});
		expect([...ui.starredIds]).toEqual([]);
		expect(ui.isLoved({ id: 'bob-favorite', starred: 'yes' })).toBe(true);
		expect(ui.toast).toBeNull();
	});

	it.each(['success', 'failure'])('ignores add and create playlist %s after signing into another account', async (outcome) => {
		const api = await import('./api');
		const { ui } = await import('./ui.svelte');
		const { auth } = await import('./session.svelte');
		const refresh = vi.spyOn(ui, 'refreshPlaylists');
		const add = delayedResponse();
		const create = delayedResponse();
		fetch.mockReturnValueOnce(add.pending).mockReturnValueOnce(create.pending);
		const songs = [{ id: 's1', title: 'Song' }];
		const pendingAdd = ui.addSongsToPlaylist({ id: 'p1', name: 'Alice playlist' }, songs);
		const pendingCreate = ui.createPlaylistWith('Alice new playlist', songs);
		expect(fetch).toHaveBeenCalledTimes(2);
		auth.signOut();
		fetch.mockResolvedValueOnce(response({}));
		await api.login({ server: 'https://music.test', apiKey: 'test-account-b' });
		ui.toast = 'Bob signed in';
		const result = outcome === 'success' ? {} : { status: 'failed', error: { code: 50 } };
		add.finish(response(result));
		create.finish(response(result));
		await Promise.all([pendingAdd, pendingCreate]);
		expect(ui.toast).toBe('Bob signed in');
		expect(refresh).not.toHaveBeenCalled();
		expect(fetch).toHaveBeenCalledTimes(3);
	});
});
