import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

class FakeParam {
	value = 1;
	curve: Float32Array | null = null;
	setTargetAtTime(v: number) {
		this.value = v;
	}
	setValueAtTime(v: number) {
		this.value = v;
		this.curve = null;
	}
	setValueCurveAtTime(curve: Float32Array) {
		this.curve = curve;
		this.value = curve[curve.length - 1];
	}
	cancelAndHoldAtTime() {}
	cancelScheduledValues() {}
}

class FakeNode {
	targets = new Set<FakeNode>();
	gain = new FakeParam();
	frequency = new FakeParam();
	Q = new FakeParam();
	type = '';
	curve: Float32Array | null = null;
	constructor(public kind = 'gain') {
		FakeContext.last?.nodes.push(this);
	}
	connect(n: FakeNode) {
		this.targets.add(n);
		return n;
	}
	disconnect(n?: FakeNode) {
		if (n) this.targets.delete(n);
		else this.targets.clear();
	}
}

class FakeContext extends EventTarget {
	static last: FakeContext;
	nodes: FakeNode[] = [];
	state: AudioContextState = 'suspended';
	currentTime = 0;
	destination!: FakeNode;
	sources: FakeNode[] = [];
	resume = vi.fn(async () => {
		this.state = 'running';
	});
	close = vi.fn(async () => {});
	suspend = vi.fn(async () => {
		this.state = 'suspended';
	});
	constructor() {
		super();
		FakeContext.last = this;
		this.destination = new FakeNode('destination');
	}
	createGain() {
		return new FakeNode();
	}
	createBiquadFilter() {
		return new FakeNode('biquad');
	}
	createWaveShaper() {
		return new FakeNode('shaper');
	}
	createDynamicsCompressor() {
		const n = new FakeNode('compressor');
		return Object.assign(n, {
			threshold: new FakeParam(),
			knee: new FakeParam(),
			ratio: new FakeParam(),
			attack: new FakeParam(),
			release: new FakeParam()
		});
	}
	createChannelSplitter() {
		return new FakeNode('splitter');
	}
	createChannelMerger() {
		return new FakeNode('merger');
	}
	createMediaElementSource() {
		const n = new FakeNode('source');
		this.sources.push(n);
		return n;
	}
}

/** Every node reachable from `from`. */
function reachable(from: FakeNode, seen = new Set<FakeNode>()): Set<FakeNode> {
	for (const n of from.targets) {
		if (!seen.has(n)) {
			seen.add(n);
			reachable(n, seen);
		}
	}
	return seen;
}

describe('WebAudioOutput', () => {
	beforeEach(() => {
		localStorage.clear();
		vi.resetModules();
		vi.stubGlobal('AudioContext', FakeContext);
	});
	afterEach(() => vi.unstubAllGlobals());

	async function load(wantsSound = () => true) {
		const { audioSettings } = await import('./audioSettings.svelte');
		const { WebAudioOutput } = await import('./webAudioOutput');
		const output = new WebAudioOutput(wantsSound);
		const ctx = FakeContext.last;
		output.attach(document.createElement('audio'));
		const source = ctx.sources[0];
		const path = () => [...reachable(source)];
		const volume = ctx.nodes.find((n) => n.targets.has(ctx.destination))!;
		return { audioSettings, output, ctx, source, path, volume };
	}

	it('joins an element once and reaches the speakers with nothing in between by default', async () => {
		const { output, ctx, path } = await load();
		const el = document.createElement('audio');
		output.attach(el);
		output.attach(el);
		expect(ctx.sources).toHaveLength(2); // load()'s element and this one, once each
		expect(path()).toContain(ctx.destination);
		expect(path().some((n) => n.kind === 'biquad' || n.kind === 'shaper')).toBe(false);
		output.dispose();
	});

	it('splices the EQ in only while it is on', async () => {
		const { audioSettings, output, ctx, path } = await load();
		audioSettings.setPreset('Bass Boost');
		const peaking = path().filter((n) => n.kind === 'biquad' && n.type === 'peaking');
		expect(peaking).toHaveLength(10);
		expect(peaking[0].gain.value).toBe(8);
		expect(path()).toContain(ctx.destination);

		audioSettings.setEqEnabled(false);
		// EQ is ramped out before being bypassed (click-free), so wait for that.
		await new Promise((resolve) => setTimeout(resolve, 200));
		expect(path().some((n) => n.kind === 'biquad')).toBe(false);
		output.dispose();
	});

	it('controls volume with a gain node and mutes to zero', async () => {
		const { output, volume } = await load();
		output.setVolume(0.4, false);
		expect(volume.gain.value).toBeCloseTo(0.4);
		output.setVolume(0.4, true);
		expect(volume.gain.value).toBe(0);
		output.dispose();
	});

	it('splices the karaoke vocal-cut stage in only while enabled', async () => {
		const { output, ctx, path } = await load();
		expect(path().some((n) => n.kind === 'splitter' || n.kind === 'merger')).toBe(false);

		output.setKaraoke(true);
		expect(path().some((n) => n.kind === 'splitter')).toBe(true);
		expect(path().some((n) => n.kind === 'merger')).toBe(true);
		expect(path()).toContain(ctx.destination);

		output.setKaraoke(false);
		expect(path().some((n) => n.kind === 'splitter' || n.kind === 'merger')).toBe(false);
		expect(path()).toContain(ctx.destination);
		output.dispose();
	});

	it('crossfades two elements with equal-power curves and resets a cut', async () => {
		const { output, ctx } = await load();
		const a = document.createElement('audio');
		const b = document.createElement('audio');
		output.attach(a);
		output.attach(b);
		// source → fade → bus, per element
		const fadeOf = (i: number) => [...ctx.sources[i].targets][0];
		const [fadeA, fadeB] = [fadeOf(1), fadeOf(2)];
		output.crossfade(a, b, 4);
		expect(fadeA.gain.curve![0]).toBeCloseTo(1);
		expect(fadeA.gain.value).toBeCloseTo(0);
		expect(fadeB.gain.curve![0]).toBeCloseTo(0);
		// Near equal power: halfway, a slight dip (~-1.5 dB), not the -6 dB of linear ramps.
		const mid = Math.floor(fadeB.gain.curve!.length / 2);
		const power = fadeA.gain.curve![mid] ** 2 + fadeB.gain.curve![mid] ** 2;
		expect(power).toBeGreaterThan(0.6);
		expect(power).toBeLessThan(1);
		// The new song comes in gradually: still below half level a third of the way.
		expect(fadeB.gain.curve![Math.floor(fadeB.gain.curve!.length / 3)]).toBeLessThan(0.5);
		output.resetFade(a);
		expect(fadeA.gain.value).toBe(1);
		output.silenceFade(b);
		expect(fadeB.gain.value).toBe(0);
		output.dispose();
	});

	it('suspends the context once nothing has played for a while, resumes on play', async () => {
		vi.useFakeTimers();
		const { output, ctx } = await load(() => false);
		ctx.state = 'running';
		const el = document.createElement('audio');
		output.attach(el);
		// jsdom elements report paused; a pause event starts the idle countdown.
		el.dispatchEvent(new Event('pause'));
		vi.advanceTimersByTime(9_000);
		expect(ctx.suspend).not.toHaveBeenCalled();
		vi.advanceTimersByTime(2_000);
		expect(ctx.suspend).toHaveBeenCalled();
		el.dispatchEvent(new Event('play'));
		expect(ctx.resume).toHaveBeenCalled();
		output.dispose();
		vi.useRealTimers();
	});

	it('keeps the context awake while the player wants sound', async () => {
		vi.useFakeTimers();
		const { WebAudioOutput } = await import('./webAudioOutput');
		const output = new WebAudioOutput(() => true);
		const ctx = FakeContext.last;
		ctx.state = 'running';
		const el = document.createElement('audio');
		output.attach(el);
		el.dispatchEvent(new Event('emptied')); // a track change
		vi.advanceTimersByTime(20_000);
		expect(ctx.suspend).not.toHaveBeenCalled();
		output.dispose();
		vi.useRealTimers();
	});

	it('does not resume a suspended context while every element is paused', async () => {
		const { output, ctx } = await load(() => true);
		const el = document.createElement('audio');
		output.attach(el);
		ctx.resume.mockClear();
		// Not one element is playing: iOS would just throw InvalidStateError.
		ctx.dispatchEvent(new Event('statechange'));
		expect(ctx.resume).not.toHaveBeenCalled();
		// A playing element brings the graph back.
		Object.defineProperty(el, 'paused', { value: false });
		ctx.dispatchEvent(new Event('statechange'));
		expect(ctx.resume).toHaveBeenCalled();
		output.dispose();
	});

	describe('audio device recovery', () => {
		beforeEach(() => vi.useFakeTimers());
		afterEach(() => vi.useRealTimers());

		async function playingOutput(wantsSound = () => true) {
			const { output, ctx } = await load(wantsSound);
			const el = document.createElement('audio');
			const paused = vi.spyOn(el, 'paused', 'get').mockReturnValue(false);
			output.attach(el);
			return { output, ctx, el, paused };
		}

		const deviceError = new DOMException('Failed to start the audio device', 'InvalidStateError');

		it('recovers a playing element after iOS releases the device, without another event or tap', async () => {
			const { output, ctx, el } = await playingOutput();
			ctx.resume.mockRejectedValueOnce(deviceError).mockRejectedValueOnce(deviceError);
			el.dispatchEvent(new Event('play'));
			ctx.dispatchEvent(new Event('statechange'));
			expect(ctx.resume).toHaveBeenCalledTimes(1);
			await vi.advanceTimersByTimeAsync(1);
			ctx.dispatchEvent(new Event('statechange'));
			expect(ctx.resume).toHaveBeenCalledTimes(1);
			await vi.advanceTimersByTimeAsync(10_000);
			expect(ctx.resume).toHaveBeenCalledTimes(3);
			expect(ctx.state).toBe('running');
			output.dispose();
		});

		it.each(['gesture', 'explicit play'])('supersedes a pending automatic resume on %s', async (action) => {
			const { output, ctx, el } = await playingOutput();
			ctx.state = 'running';
			document.dispatchEvent(new Event('pointerdown')); // the initial unlock listeners retire
			ctx.state = 'suspended';
			let rejectOld!: (reason: unknown) => void;
			let finishNew!: () => void;
			ctx.resume
				.mockImplementationOnce(() => new Promise<void>((_, reject) => { rejectOld = reject; }))
				.mockImplementationOnce(() => new Promise<void>((resolve) => { finishNew = resolve; }));

			el.dispatchEvent(new Event('play'));
			ctx.dispatchEvent(new Event('statechange'));
			expect(ctx.resume).toHaveBeenCalledTimes(1);
			if (action === 'gesture') document.dispatchEvent(new Event('pointerdown'));
			else output.resume();
			expect(ctx.resume).toHaveBeenCalledTimes(2);

			rejectOld(deviceError);
			await vi.advanceTimersByTimeAsync(1);
			expect(vi.getTimerCount()).toBe(0);
			ctx.dispatchEvent(new Event('statechange'));
			expect(ctx.resume).toHaveBeenCalledTimes(2);
			ctx.state = 'running';
			finishNew();
			await vi.advanceTimersByTimeAsync(10_000);
			expect(ctx.resume).toHaveBeenCalledTimes(2);
			output.dispose();
		});

		it('accepts lock-screen Play while the player is still resuming after a hidden interruption', async () => {
			localStorage.setItem('music.audio', JSON.stringify({ engine: 'webaudio' }));
			localStorage.setItem('music.queue', JSON.stringify({ queue: [{ id: 'a', title: 'A' }], index: 0 }));
			const session = Object.assign(new EventTarget(), { state: 'interrupted' });
			const setActionHandler = vi.fn<(action: MediaSessionAction, handler: MediaSessionActionHandler) => void>();
			Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session });
			Object.defineProperty(navigator, 'mediaSession', { configurable: true, value: { setActionHandler } });
			vi.stubGlobal('MediaMetadata', class {});
			const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
			const { audioSettings } = await import('../playback/audioSettings.svelte');
			Object.defineProperty(audioSettings, 'activeEngine', { value: 'webaudio', configurable: true });
			const { getPlayer } = await import('../player.svelte');
			const player = getPlayer();
			try {
				// restore() is timing-dependent across the file; make the target explicit.
				(player as any).queue = [{ id: 'a', title: 'A' }];
				(player as any).index = 0;
				const audio = document.querySelector('audio')!;
				audio.src = 'blob:interrupted-track';
				const paused = vi.spyOn(audio, 'paused', 'get').mockReturnValue(true);
				vi.spyOn(audio, 'load').mockImplementation(() => {});
				vi.spyOn(audio, 'pause').mockImplementation(() => {});
				vi.spyOn(audio, 'play').mockImplementation(async () => {
					paused.mockReturnValue(false);
					audio.dispatchEvent(new Event('play'));
				});
				const ctx = FakeContext.last;
				let rejectOld!: (reason: unknown) => void;
				ctx.resume.mockImplementationOnce(() => new Promise<void>((_, reject) => { rejectOld = reject; }));
				ctx.resume.mockClear();
				ctx.state = 'suspended';
				audio.dispatchEvent(new Event('pause'));
				session.dispatchEvent(new Event('statechange'));
				session.state = 'active';
				session.dispatchEvent(new Event('statechange'));
				const beforeLockScreenPlay = ctx.resume.mock.calls.length;
				const play = setActionHandler.mock.calls.find(([action]) => action === 'play')![1];
				play({ action: 'play' });
				expect(ctx.resume.mock.calls.length).toBeGreaterThan(beforeLockScreenPlay);
				expect(ctx.state).toBe('running');
				rejectOld(deviceError);
				await vi.advanceTimersByTimeAsync(1_000);
				expect(ctx.resume.mock.calls.length).not.toBeGreaterThan(beforeLockScreenPlay + 1);
			} finally {
				player.destroy();
				delete (globalThis as { __musicPlayer?: unknown }).__musicPlayer;
				delete (navigator as { audioSession?: unknown }).audioSession;
				delete (navigator as { mediaSession?: unknown }).mediaSession;
				hidden.mockRestore();
			}
		});

		it('resumes a hidden iOS interruption when pause precedes statechange and WebAudio returns to suspended', async () => {
			localStorage.setItem('music.audio', JSON.stringify({ engine: 'webaudio' }));
			localStorage.setItem('music.queue', JSON.stringify({ queue: [{ id: 'a', title: 'A' }], index: 0 }));
			const session = Object.assign(new EventTarget(), { state: undefined as string | undefined });
			const setActionHandler = vi.fn();
			Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session });
			Object.defineProperty(navigator, 'mediaSession', { configurable: true, value: { setActionHandler } });
			vi.stubGlobal('MediaMetadata', class {});
			const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
			const { audioSettings } = await import('../playback/audioSettings.svelte');
			Object.defineProperty(audioSettings, 'activeEngine', { value: 'webaudio', configurable: true });
			const { getPlayer } = await import('../player.svelte');
			const player = getPlayer();
			try {
				(player as any).queue = [{ id: 'a', title: 'A' }];
				(player as any).index = 0;
				const audio = document.querySelector('audio')!;
				const ctx = FakeContext.last;
				ctx.resume.mockImplementation(async () => {
					ctx.state = 'running';
					ctx.dispatchEvent(new Event('statechange'));
				});
				let paused = true;
				vi.spyOn(audio, 'paused', 'get').mockImplementation(() => paused);
				vi.spyOn(audio, 'load').mockImplementation(() => {});
				vi.spyOn(audio, 'pause').mockImplementation(() => {
					if (paused) return;
					paused = true;
					audio.dispatchEvent(new Event('pause'));
				});
				const play = vi.spyOn(audio, 'play').mockImplementation(async () => {
					paused = false;
					audio.dispatchEvent(new Event('play'));
					audio.dispatchEvent(new Event('playing'));
				});

				player.resume();
				await vi.advanceTimersByTimeAsync(0);
				expect(player.playing).toBe(true);
				expect(ctx.state).toBe('running');

				// iOS 18.x: pause lands milliseconds before the opaque session change,
				// 58 s into the song. At this moment the pause looks like a user pause.
				const clock = vi.spyOn(performance, 'now').mockReturnValue(58_000);
				audio.pause();
				expect(player.playing).toBe(false);
				// WebAudio reports the interruption and iOS reports its session change.
				ctx.state = 'interrupted';
				ctx.dispatchEvent(new Event('statechange'));
				session.dispatchEvent(new Event('statechange'));
				// iOS gives the device back while the page is still hidden; timers may
				// never run again, so recovery must happen on this statechange.
				play.mockClear();
				ctx.state = 'suspended';
				ctx.dispatchEvent(new Event('statechange'));
				expect(play).toHaveBeenCalledOnce();
				expect(ctx.state).toBe('running');
				expect(paused).toBe(false);
				expect(player.playing).toBe(true);
				clock.mockRestore();
			} finally {
				player.destroy();
				delete (globalThis as { __musicPlayer?: unknown }).__musicPlayer;
				delete (navigator as { audioSession?: unknown }).audioSession;
				delete (navigator as { mediaSession?: unknown }).mediaSession;
				hidden.mockRestore();
			}
		});

		it('does not resume a hidden interruption the user paused during', async () => {
			localStorage.setItem('music.audio', JSON.stringify({ engine: 'webaudio' }));
			localStorage.setItem('music.queue', JSON.stringify({ queue: [{ id: 'a', title: 'A' }], index: 0 }));
			const session = Object.assign(new EventTarget(), { state: undefined as string | undefined });
			const setActionHandler = vi.fn();
			Object.defineProperty(navigator, 'audioSession', { configurable: true, value: session });
			Object.defineProperty(navigator, 'mediaSession', { configurable: true, value: { setActionHandler } });
			vi.stubGlobal('MediaMetadata', class {});
			const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
			const { audioSettings } = await import('../playback/audioSettings.svelte');
			Object.defineProperty(audioSettings, 'activeEngine', { value: 'webaudio', configurable: true });
			const { getPlayer } = await import('../player.svelte');
			const player = getPlayer();
			try {
				(player as any).queue = [{ id: 'a', title: 'A' }];
				(player as any).index = 0;
				const audio = document.querySelector('audio')!;
				const ctx = FakeContext.last;
				ctx.resume.mockImplementation(async () => {
					ctx.state = 'running';
					ctx.dispatchEvent(new Event('statechange'));
				});
				let paused = true;
				vi.spyOn(audio, 'paused', 'get').mockImplementation(() => paused);
				vi.spyOn(audio, 'load').mockImplementation(() => {});
				vi.spyOn(audio, 'pause').mockImplementation(() => {
					if (paused) return;
					paused = true;
					audio.dispatchEvent(new Event('pause'));
				});
				const play = vi.spyOn(audio, 'play').mockImplementation(async () => {
					paused = false;
					audio.dispatchEvent(new Event('play'));
					audio.dispatchEvent(new Event('playing'));
				});

				player.resume();
				await vi.advanceTimersByTimeAsync(0);
				const clock = vi.spyOn(performance, 'now').mockReturnValue(58_000);
				audio.pause();
				ctx.state = 'interrupted';
				ctx.dispatchEvent(new Event('statechange'));
				player.pause();
				play.mockClear();
				ctx.state = 'suspended';
				ctx.dispatchEvent(new Event('statechange'));
				expect(play).not.toHaveBeenCalled();
				clock.mockRestore();
			} finally {
				player.destroy();
				delete (globalThis as { __musicPlayer?: unknown }).__musicPlayer;
				delete (navigator as { audioSession?: unknown }).audioSession;
				delete (navigator as { mediaSession?: unknown }).mediaSession;
				hidden.mockRestore();
			}
		});

		it('tells the player to pause when retries are exhausted or the OS takes the device', async () => {
			const { WebAudioOutput } = await import('./webAudioOutput');
			const interrupted = vi.fn();
			const unavailable = vi.fn();
			const output = new WebAudioOutput(() => true, interrupted, unavailable);
			const ctx = FakeContext.last;
			const el = document.createElement('audio');
			vi.spyOn(el, 'paused', 'get').mockReturnValue(false);
			output.attach(el);

			ctx.resume.mockRejectedValue(deviceError);
			el.dispatchEvent(new Event('play'));
			await vi.advanceTimersByTimeAsync(60_000);
			expect(unavailable).toHaveBeenCalledTimes(1);

			ctx.state = 'interrupted';
			ctx.dispatchEvent(new Event('statechange'));
			expect(interrupted).toHaveBeenCalledTimes(1);
			output.dispose();
		});

		it('stops after repeated device failures and still accepts a gesture', async () => {
			const { output, ctx, el } = await playingOutput();
			ctx.resume.mockRejectedValue(deviceError);
			el.dispatchEvent(new Event('play'));
			await vi.advanceTimersByTimeAsync(60_000);
			const attempts = ctx.resume.mock.calls.length;
			expect(attempts).toBeGreaterThan(1);
			expect(attempts).toBeLessThan(10);
			ctx.dispatchEvent(new Event('statechange'));
			await vi.advanceTimersByTimeAsync(60_000);
			expect(ctx.resume).toHaveBeenCalledTimes(attempts);
			ctx.resume.mockImplementationOnce(async () => { ctx.state = 'running'; });
			document.dispatchEvent(new Event('pointerdown'));
			expect(ctx.state).toBe('running');
			output.dispose();
		});

		it('retries on a hidden element play event instead of waiting for a frozen timer', async () => {
			const { output, ctx, el } = await playingOutput();
			const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
			try {
				ctx.resume.mockRejectedValueOnce(deviceError);
				el.dispatchEvent(new Event('play'));
				await vi.advanceTimersByTimeAsync(0);
				expect(vi.getTimerCount()).toBe(1);
				el.dispatchEvent(new Event('play'));
				expect(ctx.resume).toHaveBeenCalledTimes(2);
				expect(ctx.state).toBe('running');
				expect(vi.getTimerCount()).toBe(0);
			} finally {
				hidden.mockRestore();
				output.dispose();
			}
		});

		it.each(['pause', 'intent', 'dispose', 'policy'])('skips the retry after %s', async (reason) => {
			let wanted = true;
			const { output, ctx, el, paused } = await playingOutput(() => wanted);
			const error = reason === 'policy' ? new DOMException('Gesture required', 'NotAllowedError') : deviceError;
			ctx.resume.mockRejectedValueOnce(error);
			el.dispatchEvent(new Event('play'));
			await vi.advanceTimersByTimeAsync(1);
			if (reason === 'pause') {
				paused.mockReturnValue(true);
				el.dispatchEvent(new Event('pause'));
			}
			if (reason === 'intent') wanted = false;
			if (reason === 'dispose') output.dispose();
			await vi.advanceTimersByTimeAsync(30_000);
			expect(ctx.resume).toHaveBeenCalledTimes(1);
			if (reason === 'policy') {
				document.dispatchEvent(new Event('pointerdown'));
				expect(ctx.state).toBe('running');
			}
			if (reason !== 'dispose') output.dispose();
		});
	});

	it('resumes the suspended context on the first tap', async () => {
		const { output, ctx } = await load();
		document.dispatchEvent(new Event('pointerdown'));
		expect(ctx.resume).toHaveBeenCalled();
		output.dispose();
		expect(ctx.close).toHaveBeenCalled();
	});
});

describe('audioSettings', () => {
	beforeEach(() => {
		localStorage.clear();
		vi.resetModules();
	});

	it('keeps the engine the page started with until a restart', async () => {
		const { audioSettings } = await import('./audioSettings.svelte');
		expect(audioSettings.activeEngine).toBe('element');
		audioSettings.setEngine('webaudio');
		expect(audioSettings.restartNeeded).toBe(true);

		audioSettings.flush();
		vi.resetModules();
		const reloaded = (await import('./audioSettings.svelte')).audioSettings;
		expect(reloaded.activeEngine).toBe('webaudio');
		expect(reloaded.restartNeeded).toBe(false);
	});

	it('marks a dragged band as Custom and persists it', async () => {
		const { audioSettings } = await import('./audioSettings.svelte');
		audioSettings.setPreset('Rock');
		audioSettings.setBand(0, 40);
		expect(audioSettings.preset).toBe('Custom');
		expect(audioSettings.gains[0]).toBe(12);

		audioSettings.flush();
		vi.resetModules();
		const reloaded = (await import('./audioSettings.svelte')).audioSettings;
		expect(reloaded.preset).toBe('Custom');
		expect(reloaded.gains[0]).toBe(12);
		expect(reloaded.eqEnabled).toBe(true);
	});
});
