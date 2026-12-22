// Web Audio output for the player (Settings › Playback › Web Audio). Every audio
// element the player creates is fed into one graph:
//
//   element → MediaElementSource → fade ─┐
//   element → MediaElementSource → fade ─┴→ bus → [KaraokeCut] → karaokeOut → [preamp → 10 EQ bands] → eqOut → volume → speakers
//
// Optional stages are spliced in only while they are on, so the default path is
// bus → eqOut → volume: biquads and shapers cost battery even when they do nothing.
// Volume is a GainNode, which iOS honours (it ignores `audio.volume`).
// Kept apart from the player so the plain <audio> engine never touches any of this.
import { audioSettings } from './audioSettings.svelte';
import { logPlayback } from './debugLog';
import { EQ_BAND_COUNT, EQ_FREQUENCIES } from './eqPresets';

const EQ_Q = 1.4;
/** Seconds for volume and EQ moves to settle: quick, without zipper noise. */
const RAMP_S = 0.03;
/** Crossfade curves: cos/sin raised to this (see `crossfade`). */
const FADE_SHAPE = 1.5;
const FADE_STEPS = 64;
/** Equal-power crossfade curves, softened by FADE_SHAPE. Built once; never written to. */
const FADE_OUT_CURVE = new Float32Array(FADE_STEPS);
const FADE_IN_CURVE = new Float32Array(FADE_STEPS);
for (let i = 0; i < FADE_STEPS; i++) {
	const t = (i / (FADE_STEPS - 1)) * (Math.PI / 2);
	FADE_OUT_CURVE[i] = Math.cos(t) ** FADE_SHAPE;
	FADE_IN_CURVE[i] = Math.sin(t) ** FADE_SHAPE;
}
/** Element events after which the context may go idle. */
const IDLE_EVENTS = ['pause', 'ended', 'emptied'] as const;
/**
 * Paused this long, the context is suspended. A running context renders silence
 * nonstop, keeping the audio hardware open and the CPU out of deep sleep.
 */
const IDLE_SUSPEND_MS = 10_000;
// The element can restart before iOS finishes restoring the headphone route.
const DEVICE_RETRY_MS = [250, 500, 1000, 2000, 4000];

type AudioContextCtor = typeof AudioContext;

/**
 * Drops `param`'s automation from `now` on, keeping its current value. Also ends a
 * value curve still running, which cancelScheduledValues alone leaves in place in
 * some browsers (and a new curve overlapping it throws).
 */
function hold(param: AudioParam, now: number) {
	if (typeof param.cancelAndHoldAtTime === 'function') param.cancelAndHoldAtTime(now);
	else param.cancelScheduledValues(now);
}

/**
 * Real-time mid-side vocal cut for karaoke: subtracts the centered mono voice
 * (L − R on left, R − L on right) above ~150 Hz while preserving the mono low-end
 * (kick/bass) so the backing track stays full.
 *
 * R − L is just −(L − R), so the side signal is built and filtered once, in mono,
 * and only inverted for the right channel: half the biquad work of filtering both.
 */
class KaraokeCut {
	readonly input: GainNode;
	readonly output: GainNode;

	constructor(ctx: AudioContext) {
		this.input = ctx.createGain();
		this.output = ctx.createGain();

		// side = L − R (mono: a GainNode mixes its two mono inputs into one channel).
		const splitter = ctx.createChannelSplitter(2);
		const side = ctx.createGain();
		const negR = ctx.createGain();
		negR.gain.value = -1;
		this.input.connect(splitter);
		splitter.connect(side, 0);
		splitter.connect(negR, 1).connect(side);

		const sideHighpass = ctx.createBiquadFilter();
		sideHighpass.type = 'highpass';
		sideHighpass.frequency.value = 180;
		sideHighpass.Q.value = Math.SQRT1_2;

		// Roll off >4.5 kHz on the L-R side channel: vocal sibilance, stereo reverb,
		// and lossy joint-stereo coding noise live here and sound scratchy when center is cut.
		const sideTame = ctx.createBiquadFilter();
		sideTame.type = 'highshelf';
		sideTame.frequency.value = 4200;
		sideTame.gain.value = -10;

		const sideGain = ctx.createGain();
		sideGain.gain.value = 0.85;
		side.connect(sideHighpass).connect(sideTame).connect(sideGain);

		// Left gets the filtered side, right its inverse.
		const merger = ctx.createChannelMerger(2);
		const invert = ctx.createGain();
		invert.gain.value = -1;
		sideGain.connect(merger, 0, 0);
		sideGain.connect(invert).connect(merger, 0, 1);
		merger.connect(this.output);

		const bassLowpass = ctx.createBiquadFilter();
		bassLowpass.type = 'lowpass';
		bassLowpass.frequency.value = 180;
		bassLowpass.Q.value = Math.SQRT1_2;

		const bassGain = ctx.createGain();
		bassGain.gain.value = 0.9;
		this.input.connect(bassLowpass).connect(bassGain).connect(this.output);
	}
}

export class WebAudioOutput {
	private readonly ctx: AudioContext;
	private readonly bus: GainNode;
	private readonly karaokeOut: GainNode;
	private karaokeCut: KaraokeCut | null = null;
	private karaokeEnabled = false;
	private karaokeRouted: boolean | null = null;
	private readonly preamp: GainNode;
	private readonly filters: BiquadFilterNode[];
	private readonly eqOut: GainNode;
	private readonly volume: GainNode;
	private readonly channels = new WeakMap<HTMLMediaElement, { source: MediaElementAudioSourceNode; fade: GainNode }>();
	/** Whether the bus feeds the EQ; null until first routed. */
	private eqRouted: boolean | null = null;
	/** Last values handed to the params, so repeated identical calls add no automation. */
	private readonly appliedGains = new Float64Array(EQ_BAND_COUNT).fill(NaN);
	private appliedPreamp = NaN;
	private appliedVolume = NaN;
	/** Pending switch to the EQ bypass, once the bands have ramped back to flat. */
	private bypassTimer: ReturnType<typeof setTimeout> | undefined;
	/** One-sample silence for `kickAudioDevice`, allocated once. */
	private silentBuffer: AudioBuffer | null = null;
	private readonly stopSettings: () => void;
	private readonly unlockEvents = ['pointerdown', 'touchend', 'keydown'] as const;
	private readonly elements = new Set<HTMLMediaElement>();
	private idleTimer: ReturnType<typeof setTimeout> | undefined;
	private retryTimer: ReturnType<typeof setTimeout> | undefined;
	private retryIndex = 0;
	private pendingResume?: { explicit: boolean };
	/**
	 * `resume()` is guaranteed to reject InvalidStateError while the OS holds an
	 * interruption (Web Audio spec §Interruption). Retrying on a timer is pointless;
	 * wait for `statechange` to running or for the page to come back to foreground.
	 */
	private awaitingInterruptionEnd = false;
	private notifiedInterrupted = false;
	private forceNextUserResume = false;
	private disposed = false;

	/**
	 * `wantsSound()`: the player means to be playing, so a suspended context is resumed.
	 */
	constructor(
		private readonly wantsSound: () => boolean,
		/** The OS took the device: pause for real, but playback is still wanted. */
		private readonly onInterrupted: () => void = () => { },
		/** Retries are exhausted: no sound is possible, so stop claiming to play. */
		private readonly onUnavailable: () => void = () => { },
		/** The OS gave the device back after an interruption: try playing again. */
		private readonly onInterruptionEnded: () => void = () => { }
	) {
		const Ctor: AudioContextCtor =
			window.AudioContext ?? (window as unknown as { webkitAudioContext: AudioContextCtor }).webkitAudioContext;
		this.ctx = new Ctor({ latencyHint: 'playback' });
		this.bus = this.ctx.createGain();
		this.karaokeOut = this.ctx.createGain();
		this.preamp = this.ctx.createGain();
		this.eqOut = this.ctx.createGain();
		this.volume = this.ctx.createGain();
		this.filters = EQ_FREQUENCIES.map((frequency) => {
			const f = this.ctx.createBiquadFilter();
			f.type = 'peaking';
			f.frequency.value = frequency;
			f.Q.value = EQ_Q;
			return f;
		});
		let prev: AudioNode = this.preamp;
		for (const f of this.filters) {
			prev.connect(f);
			prev = f;
		}
		prev.connect(this.eqOut);
		this.eqOut.connect(this.volume);
		this.volume.connect(this.ctx.destination);

		this.applySettings();
		this.stopSettings = audioSettings.onChange(() => this.applySettings());
		this.ctx.addEventListener('statechange', this.onStateChange);
		// A context starts suspended until a user gesture resumes it (the same unlock
		// howler.js does). Any tap on the page counts, not just the play button.
		for (const type of this.unlockEvents) document.addEventListener(type, this.unlock, true);
	}

	/** Hardware sample rate of the underlying AudioContext. */
	get sampleRate(): number {
		return this.ctx.sampleRate;
	}

	/** Route an element's sound through the graph. An element can only ever join one. */
	attach(el: HTMLMediaElement) {
		if (this.channels.has(el)) return;
		const fade = this.ctx.createGain();
		const source = this.ctx.createMediaElementSource(el);
		source.connect(fade).connect(this.bus);
		this.channels.set(el, { source, fade });
		this.elements.add(el);
		el.addEventListener('play', this.onElementPlay);
		for (const type of IDLE_EVENTS) el.addEventListener(type, this.onElementIdle);
	}

	/**
	 * Takes an element that is being thrown away out of the graph, so it and its nodes
	 * can be collected (and idle checks stop visiting it). It can't be attached again.
	 */
	detach(el: HTMLMediaElement) {
		const channel = this.channels.get(el);
		if (!channel) return;
		channel.source.disconnect();
		channel.fade.disconnect();
		this.channels.delete(el);
		this.elements.delete(el);
		el.removeEventListener('play', this.onElementPlay);
		for (const type of IDLE_EVENTS) el.removeEventListener(type, this.onElementIdle);
	}

	/**
	 * Fades `from` out and `to` in over `seconds`. Equal-power curves (cos/sin)
	 * softened by a power of 1.5: the new song comes in more gradually and the old
	 * one holds longer, with a slight dip (about -1.5 dB) mid-way instead of the two
	 * songs competing at near full level.
	 */
	crossfade(from: HTMLMediaElement, to: HTMLMediaElement, seconds: number) {
		const out = this.channels.get(from)?.fade.gain;
		const inn = this.channels.get(to)?.fade.gain;
		if (!out || !inn) return;
		const now = this.ctx.currentTime;
		// Start where the outgoing fade is now (it may have been mid-ramp).
		const level = out.value;
		const fadeOut = FADE_OUT_CURVE.map((v) => v * level);
		for (const param of [out, inn]) hold(param, now);
		try {
			out.setValueCurveAtTime(fadeOut, now, seconds);
			inn.setValueCurveAtTime(FADE_IN_CURVE, now, seconds);
		} catch (e) {
			logPlayback('crossfade-failed', String(e));
			for (const param of [out, inn]) hold(param, now);
			out.setValueAtTime(0, now);
			inn.setValueAtTime(1, now);
		}
	}

	/** `el` silent until a crossfade brings it in. */
	silenceFade(el: HTMLMediaElement) {
		const param = this.channels.get(el)?.fade.gain;
		if (!param) return;
		const now = this.ctx.currentTime;
		hold(param, now);
		param.setValueAtTime(0, now);
	}

	/** `el` at full level right away: a track started without a crossfade. */
	resetFade(el: HTMLMediaElement) {
		const param = this.channels.get(el)?.fade.gain;
		if (!param) return;
		const now = this.ctx.currentTime;
		hold(param, now);
		param.setValueAtTime(1, now);
	}

	/** Smooth fade-in when a track starts (manual change or without crossfade) to prevent harsh pops. */
	quickFadeIn(el: HTMLMediaElement, duration = 0.22) {
		const param = this.channels.get(el)?.fade.gain;
		if (!param) return;
		if (this.ctx.state !== 'running') {
			this.resetFade(el);
			return;
		}
		const now = this.ctx.currentTime;
		hold(param, now);
		param.setValueAtTime(0, now);

		const ramp = () => {
			const t = this.ctx.currentTime;
			hold(param, t);
			param.setValueAtTime(0, t);
			try {
				param.linearRampToValueAtTime(1, t + duration);
			} catch {
				param.setValueAtTime(1, t);
			}
		};
		el.addEventListener('playing', ramp, { once: true });
	}

	setVolume(level: number, muted: boolean) {
		const value = muted ? 0 : Math.max(0, Math.min(1, level));
		// Volume slider drags call this many times a second, often with the same value.
		if (value === this.appliedVolume) return;
		this.appliedVolume = value;
		this.volume.gain.setTargetAtTime(value, this.ctx.currentTime, RAMP_S);
	}

	/** Real-time mid-side vocal cut for instant client-side karaoke. */
	setKaraoke(enabled: boolean) {
		if (this.karaokeEnabled === enabled) return;
		this.karaokeEnabled = enabled;
		this.applyKaraoke();
	}

	/** Play a 1-sample silent buffer directly to destination to force iOS CoreAudio to bind the hardware device. */
	private kickAudioDevice() {
		try {
			// Called next to every play(): reuse one buffer rather than allocating each time.
			this.silentBuffer ??= this.ctx.createBuffer(1, 1, 22050);
			const source = this.ctx.createBufferSource();
			source.buffer = this.silentBuffer;
			source.connect(this.ctx.destination);
			source.start(0);
		} catch {
			/* ignore */
		}
	}

	private armUnlock() {
		for (const type of this.unlockEvents) {
			document.addEventListener(type, this.unlock, { capture: true, once: true });
		}
	}

	/**
	 * Clear a `resume()` Safari left pending while iOS owned the device, and make
	 * the next resume an explicit one. Does not call `ctx.resume()` itself, so the
	 * play() that follows makes exactly one attempt.
	 */
	prepareForegroundResume() {
		this.pendingResume = undefined;
		this.awaitingInterruptionEnd = false;
		this.clearDeviceRetry();
		this.forceNextUserResume = true;
	}

	/** Called next to every `audio.play()`; inside a tap this is what unlocks the context. */
	resume(fromTransport = false) {
		void this.tryResume(fromTransport ? 'user' : 'play');
	}

	private async tryResume(trigger: 'automatic' | 'play' | 'user' = 'automatic') {
		if (this.disposed || this.ctx.state === 'closed') return;
		clearTimeout(this.idleTimer);
		if (this.forceNextUserResume) {
			this.forceNextUserResume = false;
			trigger = 'user';
		}
		// Safari may leave a resume pending until activation. A fresh transport Play
		// or DOM gesture must call resume() itself, even after the player tried.
		if (this.pendingResume && (trigger === 'automatic' || (trigger === 'play' && this.pendingResume.explicit))) return;
		if (this.awaitingInterruptionEnd && trigger !== 'user') return;
		if (trigger !== 'automatic') this.clearDeviceRetry();
		this.kickAudioDevice();
		if (this.ctx.state === 'running') return;
		const attempt = { explicit: trigger !== 'automatic' };
		this.pendingResume = attempt;
		this.armUnlock();
		try {
			await this.ctx.resume();
			if (this.pendingResume === attempt) this.kickAudioDevice();
		} catch (e) {
			if (this.pendingResume !== attempt) return;
			logPlayback('webaudio-resume-failed', String(e));
			if (!(e instanceof DOMException && e.name === 'InvalidStateError')) {
				// For autoplay refusals, wait for the next explicit play or gesture.
				this.retryIndex = DEVICE_RETRY_MS.length;
				if (this.wantsSound()) this.onUnavailable();
				return;
			}
			// Spec: while the context is interrupted, resume() sets state to
			// 'interrupted' and rejects. Spinning here can never succeed; wait for
			// the interruption to end (statechange) or for foreground.
			if (this.ctx.state === 'interrupted' && this.wantsSound()) {
				this.awaitingInterruptionEnd = true;
				this.clearDeviceRetry();
				return;
			}
			const delay = DEVICE_RETRY_MS[this.retryIndex];
			if (delay === undefined) {
				if (this.wantsSound()) this.onUnavailable();
				return;
			}
			if (!this.wantsSound() || !this.anyElementPlaying()) return;
			this.retryIndex++;
			this.retryTimer = setTimeout(() => {
				this.retryTimer = undefined;
				if (this.wantsSound() && this.anyElementPlaying()) void this.tryResume();
			}, delay);
		} finally {
			if (this.pendingResume === attempt) this.pendingResume = undefined;
		}
	}

	private clearDeviceRetry() {
		clearTimeout(this.retryTimer);
		this.retryTimer = undefined;
		this.retryIndex = 0;
	}

	dispose() {
		this.disposed = true;
		this.pendingResume = undefined;
		this.clearDeviceRetry();
		clearTimeout(this.idleTimer);
		clearTimeout(this.bypassTimer);
		for (const el of this.elements) {
			el.removeEventListener('play', this.onElementPlay);
			for (const type of IDLE_EVENTS) el.removeEventListener(type, this.onElementIdle);
		}
		this.stopSettings();
		this.ctx.removeEventListener('statechange', this.onStateChange);
		for (const type of this.unlockEvents) document.removeEventListener(type, this.unlock, true);
		void this.ctx.close().catch(() => { });
	}

	private unlock = () => {
		void this.tryResume('user');
		if (this.ctx.state === 'running') {
			for (const type of this.unlockEvents) document.removeEventListener(type, this.unlock, true);
		}
	};

	// iOS suspends (or 'interrupts') the context for calls, Siri and sometimes the
	// lock screen; the element keeps "playing" in silence. Ask for it back.
	private onElementPlay = () => {
		// WebKit can restart the element itself when the interruption ends. That is
		// the "device available again" signal even if statechange never arrives.
		this.awaitingInterruptionEnd = false;
		// A hidden page's timers can be frozen by iOS, so an element play event must
		// not defer to a pending retry that may never fire.
		if (this.retryTimer !== undefined && !document.hidden) return;
		this.clearDeviceRetry();
		void this.tryResume();
	};

	/** An element stopped: once none plays for a while, let the context sleep. */
	private onElementIdle = () => {
		if (!this.anyElementPlaying()) this.clearDeviceRetry();
		clearTimeout(this.idleTimer);
		this.idleTimer = setTimeout(() => {
			if (this.anyElementPlaying() || this.wantsSound() || this.ctx.state !== 'running') return;
			// Never suspend while hidden: on iOS Safari, suspending the AudioContext
			// while hidden revokes the hardware audio session, kills the media decoder
			// (MEDIA_ERR_DECODE code=3), and breaks subsequent audio device resumption.
			if (document.hidden) return;
			logPlayback('webaudio-idle', 'suspend');
			this.ctx.suspend().catch(() => { });
		}, IDLE_SUSPEND_MS);
	};

	private onStateChange = () => {
		logPlayback('webaudio-state', this.ctx.state);
		if (this.ctx.state === 'running') {
			this.pendingResume = undefined;
			this.awaitingInterruptionEnd = false;
			this.notifiedInterrupted = false;
			this.clearDeviceRetry();
			if (this.wantsSound()) this.kickAudioDevice();
			return;
		}
		// 'interrupted' means the OS owns the device; resume() would just reject.
		// WebKit can leave the element "playing" with no output, so tell the player
		// to pause for real. It keeps the request and resumes when we come back.
		if (this.ctx.state === 'interrupted') {
			// Also notify when wantsSound() is false: iOS can emit `pause` before
			// `interrupted`, so the player may need this event to restore intent.
			if (!this.notifiedInterrupted) {
				this.notifiedInterrupted = true;
				this.onInterrupted();
			}
			return;
		}
		// Web Audio spec: 'interrupted' → 'suspended' is the OS returning the device.
		// On iOS this can happen while the page is hidden and its timers are frozen,
		// with no element event to follow. Ask the player to resume right here rather
		// than waiting for the user to bring the app back to the foreground.
		if (this.notifiedInterrupted || this.awaitingInterruptionEnd) {
			this.notifiedInterrupted = false;
			this.awaitingInterruptionEnd = false;
			this.clearDeviceRetry();
			if (this.wantsSound()) this.onInterruptionEnded();
			return;
		}
		// With every element paused there is nothing to render; iOS answers
		// InvalidStateError ("Failed to start the audio device") and the log fills
		// with noise. play() resumes the context when the next track begins.
		if (
			this.retryIndex === 0 &&
			this.ctx.state !== 'closed' &&
			this.wantsSound() &&
			this.anyElementPlaying()
		)
			void this.tryResume();
	};

	/** At least one attached element is actually playing. */
	private anyElementPlaying(): boolean {
		for (const el of this.elements) if (!el.paused) return true;
		return false;
	}

	private applySettings() {
		this.applyKaraoke();
		this.applyEq();
	}

	private applyKaraoke() {
		const on = this.karaokeEnabled;
		if (on === this.karaokeRouted) return;
		if (on && !this.karaokeCut) {
			this.karaokeCut = new KaraokeCut(this.ctx);
			this.karaokeCut.output.connect(this.karaokeOut);
		}
		if (this.karaokeRouted !== null) {
			this.bus.disconnect(this.karaokeRouted ? this.karaokeCut!.input : this.karaokeOut);
		}
		this.karaokeRouted = on;
		this.bus.connect(on ? this.karaokeCut!.input : this.karaokeOut);
	}

	private applyEq() {
		const { eqEnabled, gains } = audioSettings;
		const now = this.ctx.currentTime;
		let on = false;
		let peak = 0;

		for (let i = 0; i < EQ_BAND_COUNT; i++) {
			let g = eqEnabled ? (gains[i] ?? 0) : 0;
			if (!Number.isFinite(g)) g = 0;
			if (g !== 0) on = true;
			if (g > peak) peak = g;
			// Skip unchanged bands so slider drags don't pile up automation events.
			if (g !== this.appliedGains[i]) {
				this.appliedGains[i] = g;
				this.filters[i].gain.setTargetAtTime(g, now, RAMP_S);
			}
		}

		// Headroom for boosts (half the peak, in dB), so a bass-heavy preset doesn't clip loud masters.
		const pre = 10 ** (-peak / 40);
		if (pre !== this.appliedPreamp) {
			this.appliedPreamp = pre;
			this.preamp.gain.setTargetAtTime(pre, now, RAMP_S);
		}

		clearTimeout(this.bypassTimer);
		if (on || this.eqRouted === null) {
			this.routeEq(on);
		} else if (this.eqRouted) {
			// Let filters/preamp ramp back to flat before bypassing, so the switch is inaudible.
			this.bypassTimer = setTimeout(() => this.routeEq(false), RAMP_S * 5 * 1000);
		}
	}

	private routeEq(on: boolean) {
		if (on === this.eqRouted) return;
		// Only that edge: the cutoff detector's analyser may be tapping the bus too.
		if (this.eqRouted !== null) this.karaokeOut.disconnect(this.eqRouted ? this.preamp : this.eqOut);
		this.eqRouted = on;
		// Off: skip the filters entirely (they still exist, just out of the path).
		this.karaokeOut.connect(on ? this.preamp : this.eqOut);
	}
}