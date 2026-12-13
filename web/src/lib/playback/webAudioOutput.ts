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
 */
class KaraokeCut {
	readonly input: GainNode;
	readonly output: GainNode;

	constructor(ctx: AudioContext) {
		this.input = ctx.createGain();
		this.output = ctx.createGain();

		const splitter = ctx.createChannelSplitter(2);
		const merger = ctx.createChannelMerger(2);

		const lPos = ctx.createGain();
		const rNeg = ctx.createGain();
		lPos.gain.value = 1;
		rNeg.gain.value = -1;

		const rPos = ctx.createGain();
		const lNeg = ctx.createGain();
		rPos.gain.value = 1;
		lNeg.gain.value = -1;

		const sideL = ctx.createGain();
		const sideR = ctx.createGain();

		this.input.connect(splitter);
		splitter.connect(lPos, 0);
		splitter.connect(rNeg, 1);
		lPos.connect(sideL);
		rNeg.connect(sideL);
		sideL.connect(merger, 0, 0);

		splitter.connect(rPos, 1);
		splitter.connect(lNeg, 0);
		rPos.connect(sideR);
		lNeg.connect(sideR);
		sideR.connect(merger, 0, 1);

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
		merger.connect(sideHighpass).connect(sideTame).connect(sideGain).connect(this.output);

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
	private readonly channels = new WeakMap<HTMLMediaElement, { fade: GainNode }>();
	/** Whether the bus feeds the EQ; null until first routed. */
	private eqRouted: boolean | null = null;
	private readonly stopSettings: () => void;
	private readonly unlockEvents = ['pointerdown', 'touchend', 'keydown'] as const;
	private readonly elements = new Set<HTMLMediaElement>();
	private idleTimer: ReturnType<typeof setTimeout> | undefined;
	private retryTimer: ReturnType<typeof setTimeout> | undefined;
	private retryIndex = 0;
	private pendingResume?: { explicit: boolean };
	private disposed = false;

	/**
	 * `wantsSound()`: the player means to be playing, so a suspended context is resumed.
	 */
	constructor(private readonly wantsSound: () => boolean) {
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
		this.ctx.createMediaElementSource(el).connect(fade).connect(this.bus);
		this.channels.set(el, { fade });
		this.elements.add(el);
		el.addEventListener('play', this.onElementPlay);
		for (const type of ['pause', 'ended', 'emptied']) el.addEventListener(type, this.onElementIdle);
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
		const steps = 64;
		const fadeOut = new Float32Array(steps);
		const fadeIn = new Float32Array(steps);
		for (let i = 0; i < steps; i++) {
			const t = (i / (steps - 1)) * (Math.PI / 2);
			fadeOut[i] = Math.cos(t) ** FADE_SHAPE;
			fadeIn[i] = Math.sin(t) ** FADE_SHAPE;
		}
		// Start where the outgoing fade is now (it may have been mid-ramp).
		fadeOut.forEach((v, i) => (fadeOut[i] = v * out.value));
		for (const param of [out, inn]) hold(param, now);
		try {
			out.setValueCurveAtTime(fadeOut, now, seconds);
			inn.setValueCurveAtTime(fadeIn, now, seconds);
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
			const buffer = this.ctx.createBuffer(1, 1, 22050);
			const source = this.ctx.createBufferSource();
			source.buffer = buffer;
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

	/** Called next to every `audio.play()`; inside a tap this is what unlocks the context. */
	resume(fromTransport = false) {
		void this.tryResume(fromTransport ? 'user' : 'play');
	}

	private async tryResume(trigger: 'automatic' | 'play' | 'user' = 'automatic') {
		if (this.disposed || this.ctx.state === 'closed') return;
		clearTimeout(this.idleTimer);
		// Safari may leave a resume pending until activation. A fresh transport Play
		// or DOM gesture must call resume() itself, even after the player tried.
		if (this.pendingResume && (trigger === 'automatic' || (trigger === 'play' && this.pendingResume.explicit))) return;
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
				return;
			}
			const delay = DEVICE_RETRY_MS[this.retryIndex];
			if (delay === undefined || !this.wantsSound() || !this.anyElementPlaying()) return;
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
		for (const el of this.elements) {
			el.removeEventListener('play', this.onElementPlay);
			for (const type of ['pause', 'ended', 'emptied']) el.removeEventListener(type, this.onElementIdle);
		}
		this.stopSettings();
		this.ctx.removeEventListener('statechange', this.onStateChange);
		for (const type of this.unlockEvents) document.removeEventListener(type, this.unlock, true);
		void this.ctx.close().catch(() => {});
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
		if (this.retryTimer !== undefined) return;
		this.clearDeviceRetry();
		void this.tryResume();
	};

	/** An element stopped: once none plays for a while, let the context sleep. */
	private onElementIdle = () => {
		if (!this.anyElementPlaying()) this.clearDeviceRetry();
		clearTimeout(this.idleTimer);
		this.idleTimer = setTimeout(() => {
			const silent = [...this.elements].every((el) => el.paused);
			if (!silent || this.wantsSound() || this.ctx.state !== 'running') return;
			// Never suspend while hidden: on iOS Safari, suspending the AudioContext
			// while hidden revokes the hardware audio session, kills the media decoder
			// (MEDIA_ERR_DECODE code=3), and breaks subsequent audio device resumption.
			if (document.hidden) return;
			logPlayback('webaudio-idle', 'suspend');
			this.ctx.suspend().catch(() => {});
		}, IDLE_SUSPEND_MS);
	};

	private onStateChange = () => {
		logPlayback('webaudio-state', this.ctx.state);
		if (this.ctx.state === 'running') {
			this.pendingResume = undefined;
			this.clearDeviceRetry();
			if (this.wantsSound()) this.kickAudioDevice();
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
		const on = audioSettings.eqEnabled && audioSettings.gains.some((g) => g !== 0);
		const now = this.ctx.currentTime;
		for (let i = 0; i < EQ_BAND_COUNT; i++) {
			this.filters[i].gain.setTargetAtTime(on ? (audioSettings.gains[i] ?? 0) : 0, now, RAMP_S);
		}
		// Headroom for boosts, so a bass-heavy preset doesn't clip loud masters.
		const peak = on ? Math.max(0, ...audioSettings.gains) : 0;
		this.preamp.gain.setTargetAtTime(10 ** (-peak / 2 / 20), now, RAMP_S);

		if (on === this.eqRouted) return;
		// Only that edge: the cutoff detector's analyser may be tapping the bus too.
		if (this.eqRouted !== null) this.karaokeOut.disconnect(this.eqRouted ? this.preamp : this.eqOut);
		this.eqRouted = on;
		// Off: skip the filters entirely (they still exist, just out of the path).
		this.karaokeOut.connect(on ? this.preamp : this.eqOut);
	}
}
