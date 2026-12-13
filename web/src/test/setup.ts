// jsdom on Node 22 in this workspace does not expose localStorage, but the
// player/library specs use it to seed the signed-in session. Provide a minimal
// in-memory Storage so they run without depending on Node's experimental flag.
if (typeof globalThis.localStorage === 'undefined') {
	const store = new Map<string, string>();
	const storage: Storage = {
		get length() {
			return store.size;
		},
		clear() {
			store.clear();
		},
		getItem(key: string) {
			return store.has(key) ? store.get(key)! : null;
		},
		key(index: number) {
			return Array.from(store.keys())[index] ?? null;
		},
		removeItem(key: string) {
			store.delete(key);
		},
		setItem(key: string, value: string) {
			store.set(key, String(value));
		}
	};
	Object.defineProperty(globalThis, 'localStorage', {
		value: storage,
		configurable: true,
		writable: true
	});
}
