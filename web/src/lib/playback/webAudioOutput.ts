// Web Audio output for the player (Settings › Playback › Web Audio). Every audio
// element the player creates is fed into one graph:
//
//   element → MediaElementSource → trim → fade ─┐
//   element → MediaElementSource → trim → fade ─┴→ bus → [KaraokeCut] → karaokeOut → [preamp → 10 EQ bands] → eqOut
//        eqOut → [Sound Enhancer] → volume → speakers
//
// Optional stages are spliced in only while they are on, so the default path is
// bus → eqOut → volume: biquads and shapers cost battery even when they do nothing.
// Volume is a GainNode, which iOS honours (it ignores `audio.volume`). Per element,
// `trim` holds the track's ReplayGain and `fade` the crossfade, so the two never
// fight over one parameter's automation. While the
// enhancer is on, an analyser briefly taps the bus at the start of each track to
// find where its treble was cut off (see cutoffDetector.ts).
// Kept apart from the player so the plain <audio> engine never touches any of this.
import { audioSettings } from './audioSettings.svelte';
import { CutoffDetector, enhancerMode, type EnhancerSource } from './cutoffDetector';
import { logPlayback } from './debugLog';
import { EQ_BAND_COUNT, EQ_FREQUENCIES } from './eqPresets';

const EQ_Q = 1.4;
/** Seconds for volume, EQ and enhancer moves to settle: quick, without zipper noise. */
const RAMP_S = 0.03;
/** Crossfade curves: cos/sin raised to this (see `crossfade`). */
const FADE_SHAPE = 1.5;
/**
 * Paused this long, the context is suspended. A running context renders silence
 * nonstop, keeping the audio hardware open and the CPU out of deep sleep.
 */
const IDLE_SUSPEND_MS = 10_000;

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
 * x²: every frequency f in comes out at 2f (one octave up, the "warm" even
 * harmonic of tube exciters), plus DC and difference tones the highpass after it
 * removes. Unlike a soft clipper it has no linear part, so it adds harmonics
 * only: an earlier tanh curve was nearly linear at music levels and mostly acted
 * as a harsh +6 dB treble boost.
 */
function exciterCurve(samples = 2048): Float32Array<ArrayBuffer> {
	const curve = new Float32Array(samples);
	for (let i = 0; i < samples; i++) {
		const x = (i / (samples - 1)) * 2 - 1;
		curve[i] = x * x;
	}
	return curve;
}

/** Highpass Q (dB) for a flat Butterworth knee: no resonant bump at the corner. */
const FLAT_Q_DB = -3;
/** Into the shaper after the compressor (which settles highs around -18 dBFS). */
const DRIVE = 4;

/**
 * Exciter bands per mode: `source`, the band whose octave-up harmonics are made;
 * `keep`, the highpass after the shaper (only harmonics above it are added); and
 * strength.
 */
function enhancerBands(source: EnhancerSource): { source: number; keep: number; amount: number } {
	switch (enhancerMode(source)) {
		case 'lossless':
			return { source: 3000, keep: 6000, amount: 0 };
		case 'restore': {
			// The octave below the cutoff, doubled, fills the octave above it.
			const cutoff = source.cutoff!;
			return {
				source: Math.max(3000, Math.min(10_000, cutoff / 2)),
				keep: Math.max(6000, cutoff * 0.95),
				amount: 1
			};
		}
		case 'detail':
			// Already full-band (Opus fills its top with shaped noise): only a trace,
			// at the very top, where more would just bring that noise forward.
			return { source: 6000, keep: 12_000, amount: 0.3 };
		default:
			return { source: 3500, keep: 7000, amount: 0.5 };
	}
}

/**
 * Sound Enhancer (an exciter): the signal untouched, plus generated harmonics of
 * its highs. Compressed audio loses its top end; this brings back brightness
 * (synthesised, not the lost detail itself). Given the track's cutoff it works
 * right below it, so the new harmonics land where the encoder removed the
 * original ones; lossless audio is left alone. The compressor evens out the
 * level into the shaper, so the harmonics follow the music instead of flaring
 * on loud cymbals and sibilants.
 *
 *   in ──────────────────────────────────────────────────────────────────────┐
 *   in → highpass (source) → compressor → drive → x² → highpass (keep) → wet ┴→ out
 */
class SoundEnhancer {
	readonly input: GainNode;
	readonly output: GainNode;
	private readonly wet: GainNode;
	private readonly lowCut: BiquadFilterNode;
	private readonly highPass: BiquadFilterNode;
	private level = 0.5;
	private source: EnhancerSource = { lossless: false, cutoff: null };

	constructor(private readonly ctx: AudioContext) {
		this.input = ctx.createGain();
		this.output = ctx.createGain();
		this.input.connect(this.output);

		this.lowCut = ctx.createBiquadFilter();
		this.lowCut.type = 'highpass';
		this.lowCut.Q.value = FLAT_Q_DB;
		const leveler = ctx.createDynamicsCompressor();
		leveler.threshold.value = -45;
		leveler.knee.value = 6;
		leveler.ratio.value = 20;
		leveler.attack.value = 0.002;
		leveler.release.value = 0.08;
		const drive = ctx.createGain();
		drive.gain.value = DRIVE;
		const shaper = ctx.createWaveShaper();
		shaper.curve = exciterCurve();
		shaper.oversample = '2x';
		// Keeps only the harmonics above the band (and drops x²'s DC and difference tones).
		this.highPass = ctx.createBiquadFilter();
		this.highPass.type = 'highpass';
		this.highPass.Q.value = FLAT_Q_DB;
		this.wet = ctx.createGain();
		this.input
			.connect(this.lowCut)
			.connect(leveler)
			.connect(drive)
			.connect(shaper)
			.connect(this.highPass)
			.connect(this.wet)
			.connect(this.output);
		this.update();
	}

	/** 0 (low) … 1 (high). */
	setLevel(level: number) {
		this.level = level;
		this.update();
	}

	setSource(source: EnhancerSource) {
		this.source = source;
		this.update();
	}

	private update() {
		const now = this.ctx.currentTime;
		const bands = enhancerBands(this.source);
		this.lowCut.frequency.setTargetAtTime(bands.source, now, RAMP_S);
		this.highPass.frequency.setTargetAtTime(bands.keep, now, RAMP_S);
		// Lossless audio is missing nothing: amount 0, the dry signal alone.
		this.wet.gain.setTargetAtTime((0.05 + 0.25 * this.level) * bands.amount, now, RAMP_S);
	}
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
	private readonly enhancer: SoundEnhancer;
	private readonly detector: CutoffDetector;
	private source: EnhancerSource = { lossless: false, cutoff: null };
	private lossless = false;
	private lastLossyCutoff: number | null = null;
	private readonly volume: GainNode;
	private readonly channels = new WeakMap<HTMLMediaElement, { trim: GainNode; fade: GainNode }>();
	/** Whether the bus feeds the EQ / eqOut feeds the enhancer; null until first routed. */
	private eqRouted: boolean | null = null;
	private enhancerRouted: boolean | null = null;
	private readonly stopSettings: () => void;
	private readonly unlockEvents = ['pointerdown', 'touchend', 'keydown'] as const;
	private readonly elements = new Set<HTMLMediaElement>();
	private idleTimer: ReturnType<typeof setTimeout> | undefined;

	/**
	 * `wantsSound()`: the player means to be playing, so a suspended context is resumed.
	 * `onSource`: what the Sound Enhancer knows about the playing track, as it learns it.
	 */
	constructor(
		private readonly wantsSound: () => boolean,
		private readonly onSource: (source: EnhancerSource) => void = () => {}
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
		this.enhancer = new SoundEnhancer(this.ctx);
		this.enhancer.output.connect(this.volume);
		this.volume.connect(this.ctx.destination);
		// Measured on the bus: the file as decoded, before the EQ colours it.
		this.detector = new CutoffDetector(this.ctx, this.bus, (hz) => {
			this.setSource({ lossless: false, cutoff: hz });
			logPlayback('enhancer-cutoff', `${Math.round(hz)} Hz → ${enhancerMode(this.source)}`);
		});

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
		const trim = this.ctx.createGain();
		const fade = this.ctx.createGain();
		this.ctx.createMediaElementSource(el).connect(trim).connect(fade).connect(this.bus);
		this.channels.set(el, { trim, fade });
		this.elements.add(el);
		el.addEventListener('play', this.onElementPlay);
		for (const type of ['pause', 'ended', 'emptied']) el.addEventListener(type, this.onElementIdle);
	}

	/** ReplayGain for what `el` plays (linear); `smooth` for a change mid-song. */
	setTrim(el: HTMLMediaElement, gain: number, smooth = false) {
		const param = this.channels.get(el)?.trim.gain;
		if (!param) return;
		const now = this.ctx.currentTime;
		hold(param, now);
		if (smooth) param.setTargetAtTime(gain, now, RAMP_S * 5);
		else param.setValueAtTime(gain, now);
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
		this.applyEnhancer();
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
	resume() {
		clearTimeout(this.idleTimer);
		this.kickAudioDevice();
		if (this.ctx.state === 'running') return;
		this.ctx
			.resume()
			.then(() => {
				this.kickAudioDevice();
			})
			.catch((e: unknown) => {
				logPlayback('webaudio-resume-failed', String(e));
				this.armUnlock();
			});
	}

	/**
	 * A new track started loading. A lossless file needs nothing measured; a lossy
	 * one is measured while the enhancer is on, keeping the previous lossy track's
	 * cutoff meanwhile, which usually fits (same album, same source).
	 */
	trackChanged(lossless: boolean) {
		this.lossless = lossless;
		this.detector.stop();
		this.setSource({ lossless, cutoff: lossless ? null : this.lastLossyCutoff });
		if (!lossless && audioSettings.enhancer) this.detector.start();
	}

	private setSource(source: EnhancerSource) {
		this.source = source;
		if (!source.lossless) this.lastLossyCutoff = source.cutoff;
		this.enhancer.setSource(source);
		this.onSource(source);
	}

	dispose() {
		clearTimeout(this.idleTimer);
		for (const el of this.elements) {
			el.removeEventListener('play', this.onElementPlay);
			for (const type of ['pause', 'ended', 'emptied']) el.removeEventListener(type, this.onElementIdle);
		}
		this.detector.stop();
		this.stopSettings();
		this.ctx.removeEventListener('statechange', this.onStateChange);
		for (const type of this.unlockEvents) document.removeEventListener(type, this.unlock, true);
		void this.ctx.close().catch(() => {});
	}

	private unlock = () => {
		this.resume();
		if (this.ctx.state === 'running') {
			for (const type of this.unlockEvents) document.removeEventListener(type, this.unlock, true);
		}
	};

	// iOS suspends (or 'interrupts') the context for calls, Siri and sometimes the
	// lock screen; the element keeps "playing" in silence. Ask for it back.
	private onElementPlay = () => this.resume();

	/** An element stopped: once none plays for a while, let the context sleep. */
	private onElementIdle = () => {
		clearTimeout(this.idleTimer);
		this.idleTimer = setTimeout(() => {
			const silent = [...this.elements].every((el) => el.paused);
			if (!silent || this.wantsSound() || this.ctx.state !== 'running') return;
			// Never suspend while hidden: on iOS Safari, suspending the AudioContext
			// while hidden revokes the hardware audio session, kills the media decoder
			// (MEDIA_ERR_DECODE code=3), and breaks subsequent audio device resumption.
			if (document.hidden) return;
			logPlayback('webaudio-idle', 'suspend');
			this.detector.stop();
			this.ctx.suspend().catch(() => {});
		}, IDLE_SUSPEND_MS);
	};

	private onStateChange = () => {
		logPlayback('webaudio-state', this.ctx.state);
		if (this.ctx.state !== 'running' && this.ctx.state !== 'closed' && this.wantsSound()) this.resume();
	};

	private applySettings() {
		this.applyKaraoke();
		this.applyEq();
		this.applyEnhancer();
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

	private applyEnhancer() {
		// Bypass the harmonic exciter during vocal-cut karaoke so vocal sibilance isn't amplified.
		const on = audioSettings.enhancer && !this.karaokeEnabled;
		this.enhancer.setLevel(audioSettings.enhancerLevel);
		if (on === this.enhancerRouted) return;
		const first = this.enhancerRouted === null;
		if (!first) this.eqOut.disconnect(this.enhancerRouted ? this.enhancer.input : this.volume);
		this.enhancerRouted = on;
		this.eqOut.connect(on ? this.enhancer.input : this.volume);
		// Turned on mid-track: measure the track already playing.
		if (on && !first && !this.lossless) this.detector.start();
		else if (!on) this.detector.stop();
	}
}
