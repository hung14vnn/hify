import { clear as idbClear, createStore, del as idbDel, entries as idbEntries, get as idbGet, set as idbSet } from 'idb-keyval';
import { md5 } from './md5';
import type { Album, AlbumListType, Artist, ArtistInfo, Genre, Lyrics, Playlist, Song } from './types';
import { APPLE_MUSIC_GENRES } from './genres';
export { APPLE_MUSIC_GENRES };

const API_VERSION = '1.16.1';
const CLIENT = 'hify';
const STORAGE_KEY = 'music.session';

/** Persisted credentials. The plaintext password is never stored, only the md5 token + salt. */
export interface Session {
	/** Base URL including the Subsonic mount, e.g. https://host/subsonic. */
	base: string;
	username?: string;
	token?: string;
	salt?: string;
	apiKey?: string;
	/** Retain the original cache scope when getUser supplies an API-key session's username. */
	cacheUser?: string;
}

export class SubsonicError extends Error {
	constructor(
		public code: number,
		message: string
	) {
		super(message);
	}
}

/** The hify API origin: PUBLIC_API_BASE at build time, else the page's own origin. */
export function apiOrigin(): string {
	const env = import.meta.env as Record<string, string | undefined>;
	const configured = (env.PUBLIC_API_BASE ?? '').trim();
	const fallback = typeof location !== 'undefined' ? location.origin : '';
	return (configured || fallback).replace(/\/+$/, '');
}

let session: Session | null = load();

function load(): Session | null {
	try {
		const raw = localStorage.getItem(STORAGE_KEY);
		return raw ? (JSON.parse(raw) as Session) : null;
	} catch {
		return null;
	}
}

export function getSession() {
	return session;
}

/**
 * Bearer-token sessions (this server's /auth/login) carry no username, but offline
 * copies are stored per username: without one, downloading failed with "Not signed
 * in" and saved copies were never found. Fill it in once from getUser and persist it,
 * so it is there when the device is actually offline. Auth ignores it with an apiKey.
 */
export function rememberUsername(name: string | undefined) {
	if (!session || session.username || !name) return;
	if (session.apiKey) session.cacheUser = md5(session.apiKey).slice(0, 8);
	session.username = name;
	try {
		localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
	} catch {
		/* storage unavailable */
	}
}

export function clearSession() {
	session = null;
	clearCache();
	try {
		localStorage.removeItem(STORAGE_KEY);
	} catch {
		/* storage unavailable */
	}
}

const CACHE_PREFIX = 'music.cache:';
// Bump when cached API shapes/content change so old empty or stale entries are ignored.
const CACHE_VERSION = 'v3';
type CacheEntry = { at: number; data: unknown; hash?: string };

/**
 * Cheap ~64-bit fingerprint of a JSON payload. Revalidation used to stringify the cached
 * copy a second time just to compare it with the fresh one; on a big library that is
 * noticeable main-thread work at page open, so compare fingerprints instead (the fresh
 * payload is still stringified once, which the write path needs anyway).
 */
function fingerprint(text: string): string {
	let a = 0x811c9dc5;
	let b = 0x9e3779b9;
	for (let i = 0; i < text.length; i++) {
		const c = text.charCodeAt(i);
		a = Math.imul(a ^ c, 0x01000193);
		b = Math.imul(b ^ c, 0x85ebca6b);
	}
	return `${text.length}:${a >>> 0}:${b >>> 0}`;
}
const memo = new Map<string, CacheEntry>();
export const PLAYLIST_SUMMARIES = 'playlists:summary';
const LIBRARY_STARRED = 'library:starred';
type LibraryRead = {
	hit: Promise<CacheEntry | undefined>;
	update?: Promise<{ data: unknown; changed: boolean }>;
};
// The shell and library views need different projections of the same two lists.
const libraryReads = new Map<string, LibraryRead>();
// IndexedDB rather than localStorage: async, and big libraries (getArtists, getStarred2)
// blow past the ~5 MB localStorage quota. Missing in jsdom/private mode → memory only.
const store =
	typeof indexedDB !== 'undefined' ? createStore('music-api-cache-v1', 'entries') : null;

function clearCache() {
	libraryReads.clear();
	memo.clear();
	if (store) void idbClear(store).catch(() => {});
	purgeLegacyCache();
}

/** Entries written by the old localStorage-backed `cached()`. */
function purgeLegacyCache() {
	try {
		for (const k of Object.keys(localStorage)) if (k.startsWith(CACHE_PREFIX)) localStorage.removeItem(k);
	} catch {
		/* storage unavailable */
	}
}
purgeLegacyCache();

async function readEntry(k: string): Promise<CacheEntry | undefined> {
	const hit = memo.get(k);
	if (hit || !store) return hit;
	try {
		return await idbGet<CacheEntry>(k, store);
	} catch {
		return undefined;
	}
}

const DEFAULT_MAX_AGE = 24 * 60 * 60_000;

function cacheKey(key: string) {
	const user = session?.cacheUser ?? session?.username ?? (session?.apiKey ? md5(session.apiKey).slice(0, 8) : '');
	return `${CACHE_PREFIX}${CACHE_VERSION}|${session?.base}|${user}|${key}`;
}

export interface CachedOptions<T> {
	/** Age under which the cached copy is returned without revalidating. */
	fresh?: number;
	/** Age under which a stale copy is still returned instantly (and revalidated). */
	maxAge?: number;
	/**
	 * Called with the revalidated data when a stale copy was returned and the network
	 * answer differs, so a view can swap in the fresh result.
	 */
	refresh?: (data: T) => void;
}

/**
 * Stale-while-revalidate: within `fresh` the cached copy is returned as is; up to `maxAge`
 * it's returned instantly and refreshed in the background (see `refresh`); beyond that (or
 * with nothing cached) the network is awaited. Scoped per server + user, cleared on sign-out.
 */
export async function cached<T>(
	key: string,
	fetcher: () => Promise<T>,
	{ fresh = 5 * 60_000, maxAge = DEFAULT_MAX_AGE, refresh }: CachedOptions<T> = {}
): Promise<T> {
	const k = cacheKey(key);
	const owner = session;
	let shared: LibraryRead | undefined;
	if (fresh === 0 && (key === LIBRARY_STARRED || key === PLAYLIST_SUMMARIES)) {
		shared = libraryReads.get(k);
		if (!shared) {
			shared = { hit: readEntry(k) };
			libraryReads.set(k, shared);
		}
	}
	const hit = await (shared?.hit ?? readEntry(k));
	const current = () => owner === session && (!shared || libraryReads.get(k) === shared);
	const release = () => {
		if (shared && libraryReads.get(k) === shared) libraryReads.delete(k);
	};
	if (!current()) throw new Error('Library read superseded');
	if (hit && !memo.has(k)) remember(k, hit);
	const age = hit ? Date.now() - hit.at : Infinity;
	if (hit && age < fresh) return hit.data as T;

	let req = shared?.update as Promise<{ data: T; changed: boolean }> | undefined;
	if (!req) {
		req = fetcher().then((data) => {
			if (!current()) throw new Error('Library read superseded');
			// An unchanged answer only bumps the timestamp, avoiding another disk write and render.
			const raw = JSON.stringify(data);
			const hash = fingerprint(raw);
			const changed = !hit || (hit.hash !== undefined ? hit.hash !== hash : JSON.stringify(hit.data) !== raw);
			const entry: CacheEntry = { at: Date.now(), data: changed ? data : hit!.data, hash };
			remember(k, entry);
			if (store && changed) void idbSet(k, entry, store).catch(() => {});
			return { data, changed };
		});
		if (shared) {
			shared.update = req;
			req.then(release, release);
		}
	}
	if (hit && age < maxAge) {
		if (refresh) req.then(({ data, changed }) => changed && refresh(data)).catch(() => {});
		else req.catch(() => {});
		return hit.data as T;
	}
	return req.then(({ data }) => data);
}

// Bound the in-memory copy: big libraries make each entry (artists, a songs page) sizeable.
const MEMO_LIMIT = 60;
function remember(k: string, entry: CacheEntry) {
	memo.delete(k);
	memo.set(k, entry);
	if (memo.size > MEMO_LIMIT) memo.delete(memo.keys().next().value!);
}

/** A value, or a promise of one: `{#await}` renders a plain value synchronously. */
export type Maybe<T> = T | Promise<T>;

/**
 * `cached()` whose in-memory hit comes back as a plain value rather than a promise, so a
 * view revisited in the same session paints its last state in the same frame instead of
 * flashing a spinner; the revalidation still runs (see `refresh`). Pass through otherwise.
 */
export function cachedNow<T>(key: string, fetcher: () => Promise<T>, opts: CachedOptions<T> = {}): Maybe<T> {
	const hit = memo.get(cacheKey(key));
	const usable = hit && Date.now() - hit.at < (opts.maxAge ?? DEFAULT_MAX_AGE);
	// Going back to a page just seen: show it exactly as it was, with no request and so no
	// swap (e.g. Home's random picks), the way a native back gesture behaves.
	if (usable && performance.now() - backNavigationAt < BACK_WINDOW_MS) return hit.data as T;
	const request = cached(key, fetcher, opts);
	if (usable) {
		request.catch(() => {});
		return hit.data as T;
	}
	return request;
}

let backNavigationAt = -Infinity;
// Long enough for the restored view to mount and run its loaders, short enough that a
// later action on that page (retry, sort) still revalidates.
const BACK_WINDOW_MS = 1000;

/** Called by the layout on back/forward navigation; see `cachedNow`. */
export function markBackNavigation() {
	backNavigationAt = performance.now();
}

/** `Promise.all` that stays synchronous when every input already is. */
export function allNow<T extends readonly unknown[]>(values: { [K in keyof T]: Maybe<T[K]> }): Maybe<T> {
	return values.some((v) => v instanceof Promise) ? (Promise.all(values) as Promise<T>) : (values as unknown as T);
}

function randomSalt() {
	const bytes = crypto.getRandomValues(new Uint8Array(8));
	return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
}

function authParams(s: Session): Record<string, string> {
	const p: Record<string, string> = { v: API_VERSION, c: CLIENT, f: 'json' };
	if (s.apiKey) p.apiKey = s.apiKey;
	else {
		p.u = s.username ?? '';
		p.t = s.token ?? '';
		p.s = s.salt ?? '';
	}
	return p;
}

type Params = Record<string, string | number | boolean | undefined | (string | number)[]>;

function buildUrl(s: Session, endpoint: string, params: Params = {}) {
	const url = new URL(`${s.base.replace(/\/+$/, '')}/rest/${endpoint}`, location.href);
	for (const [k, v] of Object.entries(authParams(s))) url.searchParams.set(k, v);
	for (const [k, v] of Object.entries(params)) {
		if (v === undefined) continue;
		if (Array.isArray(v)) v.forEach((item) => url.searchParams.append(k, String(item)));
		else url.searchParams.set(k, String(v));
	}
	return url.toString();
}

import { logApiError } from './playback/debugLog';

// eslint-disable-next-line @typescript-eslint/no-explicit-any
async function call<T = any>(endpoint: string, params: Params = {}, s: Session | null = session, init?: RequestInit): Promise<T> {
	if (!s) {
		const err = new SubsonicError(10, 'Not signed in');
		logApiError(endpoint, 'Not signed in');
		throw err;
	}
	let res: Response;
	try {
		res = await fetch(buildUrl(s, endpoint, params), init);
	} catch (e) {
		if (init?.signal?.aborted) throw e;
		const msg = e instanceof Error ? e.message : String(e);
		logApiError(endpoint, 'Fetch failed', msg);
		throw e;
	}
	let body;
	try {
		body = await res.json();
	} catch {
		if (init?.signal?.aborted) throw init.signal.reason;
		const msg = `Server returned ${res.status} (not a Subsonic endpoint?)`;
		logApiError(endpoint, 'Invalid JSON response', msg);
		throw new SubsonicError(0, msg);
	}
	const r = body?.['subsonic-response'];
	if (!r) {
		logApiError(endpoint, 'Unexpected response from server');
		throw new SubsonicError(0, 'Unexpected response from server');
	}
	if (r.status !== 'ok') {
		const msg = r.error?.message ?? 'Request failed';
		logApiError(endpoint, `API Error ${r.error?.code ?? 0}`, msg);
		throw new SubsonicError(r.error?.code ?? 0, msg);
	}
	return r as T;
}

/**
 * Signs in through this server's own `/auth/login` (accounts come from the
 * netflix-clone project), then keeps the bearer token in `apiKey`. Falls back
 * to plain Subsonic credentials for any other server.
 */
export async function login(opts: { server: string; username?: string; password?: string; apiKey?: string }) {
	const server = opts.server.trim().replace(/\/+$/, '').replace(/\/rest$/, '');
	if (!opts.apiKey) {
		const root = server.replace(/\/subsonic$/, '');
		try {
			const res = await fetch(`${root}/api/v1/auth/login`, {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ identifier: opts.username?.trim(), password: opts.password ?? '' })
			});
			if (res.ok) {
				const data = (await res.json()) as { token?: string };
				if (data.token) {
					const s: Session = { base: root, apiKey: data.token };
					await call('ping', {}, s);
					// Offline copies are keyed by username (see rememberUsername).
					try {
						const me = await call('getUser', { username: 'me' }, s);
						s.username = me.user?.username || undefined;
					} catch {
						/* loadMe() fills it in later */
					}
					session = s;
					localStorage.setItem(STORAGE_KEY, JSON.stringify(s));
					return s;
				}
			}
		} catch {
			/* fall through to the Subsonic path */
		}
	}
	const candidates = server.endsWith('/subsonic') ? [server] : [`${server}/subsonic`, server];
	const salt = randomSalt();
	let lastError: unknown;
	for (const base of candidates) {
		const s: Session = opts.apiKey
			? { base, apiKey: opts.apiKey.trim() }
			: { base, username: opts.username?.trim(), salt, token: md5((opts.password ?? '') + salt) };
		try {
			await call('ping', {}, s);
			session = s;
			localStorage.setItem(STORAGE_KEY, JSON.stringify(s));
			return s;
		} catch (e) {
			lastError = e;
			// An auth error means the endpoint exists and the credentials are wrong.
			if (e instanceof SubsonicError && e.code >= 10) break;
		}
	}
	throw lastError;
}

// ---- URLs -------------------------------------------------------------------

export function coverUrl(id: string | undefined, size = 300) {
	if (!id) return undefined;
	if (id.startsWith('http://') || id.startsWith('https://')) {
		if (id.includes('googleusercontent.com') || id.includes('ggpht.com')) {
			// Request what the slot actually shows (the caller already multiplies by DPR).
			// The old 800px floor made every 42px list thumbnail download and decode an
			// 800×800 JPEG.
			const target = Math.min(Math.max(Math.round(size), 64), 1200);
			if (/=w\d+-h\d+/.test(id)) {
				return id.replace(/=w\d+-h\d+[^?#]*/, `=w${target}-h${target}-l90-rj`);
			}
			if (/=s\d+/.test(id)) {
				return id.replace(/=s\d+[^?#]*/, `=s${target}`);
			}
			if (!id.includes('=')) {
				return `${id}=w${target}-h${target}-l90-rj`;
			}
		}
		if (id.includes('i.ytimg.com') || id.includes('img.youtube.com')) {
			return id.replace(/\/(default|mqdefault)\.jpg/, '/hqdefault.jpg');
		}
		return id;
	}
	if (!session) return undefined;
	// Snap to a few sizes so the browser/SW cache is shared across views.
	const snapped = [64, 150, 300, 600, 1200].find((n) => n >= size) ?? 1200;
	return buildUrl(session, 'getCoverArt', { id, size: snapped });
}

function isIOS(): boolean {
	if (typeof navigator === 'undefined') return false;
	return (
		/iPhone|iPad|iPod/i.test(navigator.userAgent) ||
		(navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
	);
}

/**
 * `fast`: the user is waiting for this to start. The server then cuts the lossless
 * lookup short and streams YouTube instead, rather than holding a new track silent.
 */
export function streamUrl(id: string, bust?: number, timeOffset?: number, format?: string, mixToken?: string, fast = false) {
	if (!session) return '';
	const params: Record<string, string | number> = { id };
	if (bust) params._ = bust;
	if (timeOffset && timeOffset > 0) params.timeOffset = Math.round(timeOffset * 100) / 100;
	if (mixToken && !params.timeOffset) {
		params.autoMix = 1;
		params.mixToken = mixToken;
	}
	if (fast) params.fast = 1;
	const fmt = format ?? (isIOS() ? 'm4a' : undefined);
	if (fmt) params.format = fmt;
	return buildUrl(session, 'stream', params);
}

export function streamMvVideoUrl(id: string, height = 720): string {
	if (!session) return '';
	return buildUrl(session, `mv/media/${id}/${height}/video`);
}

export function streamMvAudioUrl(id: string, height = 720): string {
	if (!session) return '';
	return buildUrl(session, `mv/media/${id}/${height}/audio`);
}

export interface AutoMixInfo {
	introSeconds: number;
	outroSeconds: number;
}

/** An absent result can become available once the server finishes receiving the stream. */
export async function getAutoMixInfo(id: string, mixToken: string, signal: AbortSignal): Promise<AutoMixInfo | null> {
	if (!session || !mixToken) return null;
	const { autoMixInfo } = await call<{ autoMixInfo?: AutoMixInfo }>('getAutoMixInfo', { id, mixToken }, session, { signal, cache: 'no-store' });
	return autoMixInfo && Number.isFinite(autoMixInfo.introSeconds) && Number.isFinite(autoMixInfo.outroSeconds)
		? autoMixInfo : null;
}

const warmedRecently = new Map<string, number>();
const WARM_DEDUP_MS = 60_000;

/**
 * Ask the server to resolve a track's stream without playing it. Two bytes are
 * enough: the backend caches the resolved URL, so a later Play starts instantly.
 * Fire this as soon as a track is about to be shown/hovered, not on Play.
 * Several call sites (restore, album header, row hover) can target the same song
 * within seconds; one probe per minute is plenty to keep the server cache warm.
 */
export async function warmTrack(id: string, signal?: AbortSignal, dedup = false): Promise<Response | null> {
	if (!id) return null;
	if (dedup) {
		const now = Date.now();
		const previous = warmedRecently.get(id);
		if (previous !== undefined && now - previous < WARM_DEDUP_MS) return null;
		warmedRecently.set(id, now);
		if (warmedRecently.size > 256) {
			for (const [key, at] of warmedRecently) if (now - at >= WARM_DEDUP_MS) warmedRecently.delete(key);
		}
	}
	const res = await fetch(streamUrl(id), {
		headers: { Range: 'bytes=0-1' },
		cache: 'no-store',
		signal
	}).catch(() => null);
	// Headers are all we need. A DASH track answers 200 with a piped whole-file
	// body; leaving it open would download ~40 MB per probe.
	if (res) void res.body?.cancel();
	return res;
}

export function downloadUrl(id: string, lossless = false, format?: string) {
	if (!session) return '';
	const params: Record<string, string | number | boolean> = { id };
	if (lossless) params.lossless = 1;
	const fmt = format ?? (!lossless && isIOS() ? 'm4a' : undefined);
	if (fmt) params.format = fmt;
	return buildUrl(session, 'download', params);
}

/**
 * For secondary shelves: servers may reject optional list types (DroppedNeedle has
 * no ratings, so `highest` fails), and one failed shelf shouldn't blank the page.
 */
export function optional<T>(p: Promise<T[]>): Promise<T[]>;
export function optional<T>(p: Maybe<T[]>): Maybe<T[]>;
export function optional<T>(p: Maybe<T[]>): Maybe<T[]> {
	return p instanceof Promise ? p.catch(() => []) : p;
}

// ---- Library ----------------------------------------------------------------

export async function getAlbumList(type: AlbumListType, size = 30, offset = 0, extra: Params = {}) {
	const r = await call('getAlbumList2', { type, size, offset, ...extra });
	return (r.albumList2?.album ?? []) as Album[];
}

// Album requests are kept briefly so a press on a card can start the fetch before
// the album page opens (see AlbumCard), and opening it again is instant.
const ALBUM_MEMO_MS = 2 * 60_000;
const albumRequests = new Map<string, { at: number; request: Promise<Album> }>();

export function getAlbum(id: string): Promise<Album> {
	const key = `${session?.base}|${session?.username ?? ''}|${id}`;
	const hit = albumRequests.get(key);
	if (hit && Date.now() - hit.at < ALBUM_MEMO_MS) return hit.request;
	const request = call('getAlbum', { id }).then((r) => r.album as Album);
	albumRequests.set(key, { at: Date.now(), request });
	request.catch(() => albumRequests.delete(key));
	if (albumRequests.size > 50) albumRequests.delete(albumRequests.keys().next().value!);
	return request;
}

export async function getArtists() {
	const r = await call('getArtists');
	const index = (r.artists?.index ?? []) as { name: string; artist?: Artist[] }[];
	return index.flatMap((i) => i.artist ?? []);
}

export async function getArtist(id: string) {
	const r = await call('getArtist', { id });
	return r.artist as Artist;
}

export async function getArtistInfo(id: string) {
	try {
		const r = await call('getArtistInfo2', { id, count: 12 });
		return (r.artistInfo2 ?? {}) as ArtistInfo;
	} catch {
		return {} as ArtistInfo;
	}
}

export async function getTopSongs(artist: string, count = 10) {
	try {
		const r = await call('getTopSongs', { artist, count });
		return (r.topSongs?.song ?? []) as Song[];
	} catch {
		return [];
	}
}

export async function getSimilarSongs(id: string, count = 50) {
	const r = await call('getSimilarSongs2', { id, count });
	return (r.similarSongs2?.song ?? []) as Song[];
}

/**
 * Smart Discover: one YouTube Music radio mix blended from up to five seed tracks,
 * sent as artist/title pairs (the same seeds the main frontend posts to
 * /discover/queue/smart-discover). DroppedNeedle-specific; `artist`/`title` repeat in order.
 */
export async function getSmartDiscover(seeds: { artist: string; title: string }[], count = 15) {
	const r = await call('getSimilarSongs2', {
		artist: seeds.map((s) => s.artist),
		title: seeds.map((s) => s.title),
		count
	});
	return (r.similarSongs2?.song ?? []) as Song[];
}

// Hify extensions: Spotify editorial charts and new-release playlists.
export async function getTrendingPlaylists() {
	const r = await call('getTrendingPlaylists');
	return (r.playlists?.playlist ?? []) as Playlist[];
}

/** Spotify's daily Top 50 for Vietnam or the world. */
export async function getTop50(region: 'vn' | 'global' = 'vn', count = 20) {
	const r = await call('getTop50', { region, count });
	return (r.top50?.song ?? []) as Song[];
}

/** New Music Friday songs for Vietnam or the world. */
export async function getNewReleaseSongs(scope: 'vn' | 'global' = 'vn', count = 20) {
	const r = await call('getNewReleaseSongs', { scope, count });
	return (r.newReleaseSongs?.song ?? []) as Song[];
}

/** Newest release from each artist this user plays most (empty before any history). */
export async function getNewFromArtists(count = 12) {
	const r = await call('getNewFromArtists', { count });
	return (r.newFromArtists?.album ?? []) as Album[];
}

/** Radio mixes for the artists this user plays most (empty before any history). */
export async function getForYouRadios() {
	const r = await call('getForYouRadios');
	return (r.playlists?.playlist ?? []) as Playlist[];
}

export async function getRecentlyPlayedSongs(count = 30, offset = 0) {
	const r = await call('getRecentlyPlayedSongs', { count, offset });
	return (r.recentlyPlayedSongs?.song ?? []) as Song[];
}

export async function getGenres(): Promise<Genre[]> {
	return APPLE_MUSIC_GENRES;
}

/** Online catalog the server blends into search results. */
export type SearchSource = 'spotify' | 'ytmusic' | 'youtube';

export async function search(
	query: string,
	counts = { artist: 8, album: 10, song: 20, playlist: 10 },
	songOffset = 0,
	localOnly = false,
	source: SearchSource = 'spotify'
) {
	const r = await call('search3', {
		query,
		artistCount: counts.artist,
		albumCount: counts.album,
		songCount: counts.song,
		playlistCount: counts.playlist,
		songOffset,
		localOnly,
		source
	});
	const res = r.searchResult3 ?? {};
	return {
		artists: (res.artist ?? []) as Artist[],
		albums: (res.album ?? []) as Album[],
		songs: (res.song ?? []) as Song[],
		playlists: (res.playlist ?? []) as Playlist[]
	};
}

export async function getStarred() {
	const r = await call('getStarred2');
	const s = r.starred2 ?? {};
	return {
		artists: (s.artist ?? []) as Artist[],
		albums: (s.album ?? []) as Album[],
		songs: (s.song ?? []) as Song[]
	};
}

export async function setStarred(kind: 'song' | 'album' | 'artist', id: string, starred: boolean) {
	const key = kind === 'song' ? 'id' : kind === 'album' ? 'albumId' : 'artistId';
	await changeLibrary(LIBRARY_STARRED, starred ? 'star' : 'unstar', { [key]: id });
}

// ---- Playlists --------------------------------------------------------------

export async function getPlaylists() {
	const r = await call('getPlaylists', { summary: true });
	return (r.playlists?.playlist ?? []) as Playlist[];
}

export async function getPlaylist(id: string) {
	const r = await call('getPlaylist', { id });
	return r.playlist as Playlist;
}

// A read already in flight when a mutation succeeds may describe the old library.
async function changeLibrary(key: string, endpoint: string, params: Params) {
	const owner = session;
	const k = cacheKey(key);
	const result = await call(endpoint, params);
	if (owner !== session) return result;
	libraryReads.delete(k);
	memo.delete(k);
	if (store) await idbDel(k, store).catch(() => {});
	return result;
}

export async function createPlaylist(name: string, songIds: string[] = []) {
	const r = await changeLibrary(PLAYLIST_SUMMARIES, 'createPlaylist', { name, songId: songIds });
	return r.playlist as Playlist | undefined;
}

export async function addToPlaylist(playlistId: string, songs: Song[]) {
	const songIds = songs.map((song) => song.id);
	await changeLibrary(PLAYLIST_SUMMARIES, 'updatePlaylist', {
		playlistId,
		songIdToAdd: songIds,
		songTitle: songs.map((song) => song.title),
		songArtist: songs.map((song) => song.displayArtist ?? song.artist ?? ''),
		songAlbum: songs.map((song) => song.album ?? ''),
		songDuration: songs.map((song) => song.duration ?? '')
	});
}

export async function removeFromPlaylist(playlistId: string, indexes: number[]) {
	await changeLibrary(PLAYLIST_SUMMARIES, 'updatePlaylist', { playlistId, songIndexToRemove: indexes });
}

export async function deletePlaylist(id: string) {
	await changeLibrary(PLAYLIST_SUMMARIES, 'deletePlaylist', { id });
}

// ---- Account & server -------------------------------------------------------

export interface UserInfo {
	username: string;
	adminRole?: boolean;
	/** DroppedNeedle extension: "admin", "trusted" or "user". */
	role?: string;
	scrobblingEnabled?: boolean;
	maxBitRate?: number;
}

export interface ServerInfo {
	type?: string;
	serverVersion?: string;
	version?: string;
	openSubsonic?: boolean;
}

export async function getServerInfo(): Promise<ServerInfo> {
	const r = await call('ping');
	return { type: r.type, serverVersion: r.serverVersion, version: r.version, openSubsonic: r.openSubsonic };
}

/** Subsonic requires `username`; API-key sessions don't know theirs, and the server answers for the caller anyway. */
export async function getUser(): Promise<UserInfo> {
	const r = await call('getUser', { username: session?.username || 'me' });
	return r.user as UserInfo;
}

// ---- Server downloads (into the library) ------------------------------------

/**
 * Library items were removed on the server: take them (any object whose `id` is in
 * `ids`) out of every cached answer - in memory, on disk and the pending album
 * requests - so nothing needs refetching. Timestamps are kept, so freshness and
 * revalidation work as before.
 */
async function dropFromCache(ids: ReadonlySet<string>) {
	if (!ids.size) return;
	let changed = false;
	const prune = (value: unknown): unknown => {
		if (Array.isArray(value)) {
			const kept = value.filter((item) => {
				const gone = !!item && typeof item === 'object' && ids.has((item as { id?: string }).id ?? '');
				if (gone) changed = true;
				return !gone;
			});
			return kept.map(prune);
		}
		if (value && typeof value === 'object') {
			const out: Record<string, unknown> = {};
			for (const [k, v] of Object.entries(value)) out[k] = prune(v);
			return out;
		}
		return value;
	};
	// The pruned copy when something was removed, else the original (untouched).
	const pruned = (data: unknown) => {
		changed = false;
		const next = prune(data);
		return changed ? next : data;
	};

	for (const [k, entry] of memo) {
		const data = pruned(entry.data);
		if (data !== entry.data) memo.set(k, { at: entry.at, data });
	}
	for (const [k, hit] of albumRequests) {
		albumRequests.set(k, { at: hit.at, request: hit.request.then((a) => pruned(a) as Album) });
	}
	if (!store) return;
	try {
		for (const [k, entry] of await idbEntries<string, CacheEntry>(store)) {
			const data = pruned(entry.data);
			if (data !== entry.data) await idbSet(k, { at: entry.at, data }, store);
		}
	} catch {
		/* best effort: the next revalidation corrects the disk copy */
	}
}

/** Removes a library song (`tr-` id) and its file. Returns the removed song ids. */
export async function removeLibraryTrack(id: string): Promise<string[]> {
	const r = await call('removeLibraryTrack', { id });
	const removed: string[] = r.libraryRemoval?.removedSongId ?? [];
	void dropFromCache(new Set(removed));
	return removed;
}

/**
 * Removes a library album (`al-` id) and its files. `stopWanted` stops the Wanted
 * watcher looking for a replacement. Returns the removed song ids.
 */
export async function removeLibraryAlbum(id: string, stopWanted = true): Promise<string[]> {
	const r = await call('removeLibraryAlbum', { id, stopWanted });
	const removed: string[] = r.libraryRemoval?.removedSongId ?? [];
	void dropFromCache(new Set([id, ...removed]));
	return removed;
}

/** HIGH is the lossless source's own lossy tier (AAC); LOW streams YouTube via yt-dlp. */
export type PlaybackQuality = 'HI_RES_LOSSLESS' | 'LOSSLESS' | 'HIGH' | 'LOW';

function qualityEndpoint(): string {
	if (!session) throw new SubsonicError(10, 'Not signed in');
	const root = session.base.replace(/\/subsonic$/, '');
	const params = new URLSearchParams();
	if (session.apiKey) params.set('apiKey', session.apiKey);
	return `${root}/api/v1/quality?${params.toString()}`;
}

export async function getPlaybackQuality(): Promise<PlaybackQuality> {
	const res = await fetch(qualityEndpoint());
	if (!res.ok) throw new Error('Couldn’t read playback quality');
	const data = (await res.json()) as { quality?: PlaybackQuality };
	return data.quality ?? 'LOSSLESS';
}

export async function setPlaybackQuality(value: PlaybackQuality): Promise<PlaybackQuality> {
	const res = await fetch(`${qualityEndpoint()}&value=${encodeURIComponent(value)}`, {
		method: 'POST'
	});
	if (!res.ok) throw new Error('Couldn’t change playback quality');
	const data = (await res.json()) as { quality?: PlaybackQuality };
	return data.quality ?? value;
}

/** Why an item is recommended, e.g. "Because you listened to Radiohead". */
type Reasoned<T> = T & { reason?: string };

export type RecommendationShelf = { key: string; title: string; subtitle?: string } & (
	| { kind: 'artist'; artist: Reasoned<Artist>[] }
	| { kind: 'album'; album: Reasoned<Album>[] }
	| { kind: 'song'; song: Reasoned<Song>[] }
);

export async function getRecommendations(refresh = false): Promise<RecommendationShelf[]> {
	const r = await call('getRecommendations', refresh ? { refresh } : {});
	return (r.recommendations?.shelf ?? []) as RecommendationShelf[];
}

/** This week's mixtape (seeds reshuffle every ISO week). */
export async function getDiscoverWeekly(): Promise<Song[]> {
	const r = await call('getDiscoverWeekly');
	return (r.discoverWeekly?.song ?? []) as Song[];
}

export interface DailyMix {
	id: string;
	index: number;
	name: string;
	subtitle?: string;
	/** Artist photos for the card collage, best first. */
	images?: string[];
}

export interface TodayMixes {
	mixes: DailyMix[];
	/** Artist photos for the Discover Weekly collage. */
	discoverImages: string[];
}

/** Today's Daily Mix cards; songs load per mix when it is played. */
export async function getDailyMixes(): Promise<TodayMixes> {
	const r = await call('getDailyMixes');
	const data = r.dailyMixes ?? {};
	return {
		mixes: (data.mix ?? []) as DailyMix[],
		discoverImages: (data.discover?.images ?? []) as string[]
	};
}

export async function getDailyMixSongs(index: number): Promise<Song[]> {
	const r = await call('getDailyMix', { index });
	return (r.dailyMix?.song ?? []) as Song[];
}

// ---- Playback ---------------------------------------------------------------

/**
 * Streamed YouTube (`yt-`) and Spotify (`st-`) tracks — see the backend's
 * subsonic `ids.py` — plus generated karaoke mixes (`kr-`). They aren't library
 * files, so they aren't saved as the server play queue. The streamed ones are
 * scrobbled: the server names them from the provider.
 */
function isRemoteTrack(id: string | undefined): boolean {
	return !!id && (id.startsWith('yt-') || id.startsWith('ytv-') || id.startsWith('st-') || id.startsWith('kr-'));
}

export async function scrobble(id: string, coverArt?: string) {
	try {
		await call('scrobble', { id, submission: true, time: Date.now(), ...(coverArt ? { coverArt } : {}) });
	} catch {
		/* scrobbling is best-effort */
	}
}

/** Fallback for when am-lyrics finds nothing: plain (unsynced) lyrics from the server. */
export async function getLyrics(song: Song): Promise<Lyrics | null> {
	try {
		const r = await call('getLyrics', { artist: song.artist, title: song.title });
		const text: string | undefined = r.lyrics?.value;
		if (text?.trim()) return { synced: false, lines: text.split(/\r?\n/).map((value) => ({ value })) };
	} catch {
		/* no lyrics */
	}
	return null;
}

/** A local track's karaoke mix, generated on the server from the library file. */
export interface KaraokeState {
	/** Present once something is playable: the quick vocal cut, then the AI stems. */
	song?: Song;
	sessionId?: string;
	status: 'not_generated' | 'queued' | 'processing' | 'ready' | 'failed';
	/** A playable stream exists (`song` is set). */
	streamReady: boolean;
	/** The stream is the fast vocal-cut preview rather than the AI stems. */
	preview: boolean;
	/** Whether the server has AI stem separation available. */
	aiAvailable?: boolean;
	error?: string;
}

export function getKaraoke(song: Song, sessionId?: string | null): Promise<KaraokeState> {
	return call('getKaraoke', {
		id: song.id,
		session: sessionId ?? undefined,
		title: song.title,
		artist: song.artist,
		duration: song.duration,
		coverArt: song.coverArt
	}).then((r) => (r.karaoke ?? { status: 'not_generated', streamReady: false, preview: false }) as KaraokeState);
}

/** Ends the session; the last one for a song frees its in-memory stems. */
export async function releaseKaraoke(sessionId: string): Promise<void> {
	try {
		await call('releaseKaraoke', { sessionId });
	} catch {
		/* the server also drops idle sessions */
	}
}

export async function savePlayQueue(ids: string[], current?: string, position?: number) {
	if (isRemoteTrack(current)) return;
	try {
		if (ids.length) await call('savePlayQueue', { id: ids, current, position });
	} catch {
		/* best-effort */
	}
}

export async function getPlayQueue() {
	try {
		const r = await call('getPlayQueue');
		const q = r.playQueue;
		if (!q?.entry?.length) return null;
		return {
			songs: q.entry as Song[],
			current: q.current as string | undefined,
			position: (q.position ?? 0) as number
		};
	} catch {
		return null;
	}
}
