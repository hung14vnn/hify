import { logPlayback } from './debugLog';

/** Safari's Audio Session API (iOS 17+); not in TypeScript's DOM lib yet. */
type AudioSessionLike = EventTarget & {
	type: string;
	readonly state?: 'inactive' | 'active' | 'interrupted';
};

/**
 * A system pause and a session change this close together are the same incident.
 * iOS 18.x reports `audioSession.state` as undefined and delivers the two in either
 * order, so proximity is the only link between them.
 */
const SYSTEM_PAUSE_WINDOW_MS = 2000;

type InterruptionState = 'none' | 'interrupted' | 'user-paused' | 'cancelled';

/**
 * Phone calls, Siri, alarms and AirPods removal take the iOS audio session. WebKit
 * can leave the element "playing" through a call (the clock runs on with no output)
 * and nothing resumes it afterwards, so pause for real and resume once the
 * interruption ends. Does nothing where `navigator.audioSession` is missing
 * (non-Safari, iOS < 17).
 */
export class InterruptionGuard {
	private session: AudioSessionLike | null;
	private audio: HTMLAudioElement;
	private interruption: InterruptionState = 'none';
	private systemPausedAt = -Infinity;
	/** When the session last changed; on these iOS builds it is all iOS reports. */
	private sessionChangedAt = -Infinity;

	constructor(
		audio: HTMLAudioElement,
		private resume: () => void,
		private onInterrupted: () => void = () => { }
	) {
		this.audio = audio;
		this.session = (navigator as Navigator & { audioSession?: AudioSessionLike }).audioSession ?? null;
		if (!this.session) return;
		try {
			// Media playback, like a music app: proper interruption handling, ignores the mute switch.
			this.session.type = 'playback';
		} catch {
			/* read-only on some versions */
		}
		this.session.addEventListener('statechange', this.onStateChange);
		this.audio.addEventListener('pause', this.onPause);
	}

	/** Whether iOS currently owns the audio session (or we are waiting for it back). */
	isInterrupted(): boolean {
		return this.interruption === 'interrupted';
	}

	/** The page is foreground again: let the player re-request playback if needed. */
	noteForeground() {
		if (this.interruption === 'interrupted') {
			logPlayback('interruption-visible', 'audio session was interrupted, retrying');
			this.resetInterruption();
		}
	}

	/** Move interruption tracking to the newly active native audio element. */
	setAudio(audio: HTMLAudioElement) {
		if (this.audio === audio) return;
		this.audio.removeEventListener('pause', this.onPause);
		this.audio = audio;
		this.resetInterruption();
		if (this.session) this.audio.addEventListener('pause', this.onPause);
	}

	private resetInterruption(state: InterruptionState = 'none') {
		this.interruption = state;
		this.systemPausedAt = -Infinity;
		this.sessionChangedAt = -Infinity;
	}

	private markInterrupted() {
		if (this.interruption === 'interrupted') return;
		this.interruption = 'interrupted';
		this.onInterrupted();
	}

	/** A native restart may precede the session restoration notification. */
	acceptPlay(requested: boolean): boolean {
		if (!requested && this.interruption === 'cancelled') {
			// WebKit restarted the interrupted track after the user explicitly paused it.
			this.resetInterruption('user-paused');
			this.audio.pause();
			return false;
		}
		this.resetInterruption();
		return true;
	}

	/** A pause request also cancels restoration when the element is already paused. */
	userPause() {
		const cancelled = this.interruption === 'interrupted' || this.interruption === 'cancelled';
		// Keep the system pause timestamp: its matching session notification may still be queued.
		this.interruption = cancelled ? 'cancelled' : 'user-paused';
		this.sessionChangedAt = -Infinity;
	}

	dispose() {
		this.session?.removeEventListener('statechange', this.onStateChange);
		this.audio.removeEventListener('pause', this.onPause);
	}

	private readonly onPause = () => {
		if (!this.audio.paused || this.interruption === 'user-paused' || this.interruption === 'cancelled' || this.audio.ended) return;
		this.systemPausedAt = performance.now();
		// iOS can report the session change a moment *before* WebKit pauses the
		// element; that change is this pause's interruption, not an unrelated one.
		if (this.session?.state === 'interrupted' ||
			(!this.session?.state && this.systemPausedAt - this.sessionChangedAt < SYSTEM_PAUSE_WINDOW_MS)) {
			this.markInterrupted();
		}
	};

	private readonly onStateChange = () => {
		const state = this.session?.state;
		const now = performance.now();
		logPlayback('audio-session', `${state} paused=${this.audio.paused}`);
		if (this.audio.ended || this.interruption === 'cancelled') return;
		const recentPause = now - this.systemPausedAt < SYSTEM_PAUSE_WINDOW_MS;
		if (this.interruption === 'user-paused') {
			if (recentPause && (!state || state === 'interrupted')) this.resetInterruption('cancelled');
			return;
		}
		if (this.interruption === 'interrupted' && (state === 'active' || !state)) {
			this.resetInterruption();
			if (this.audio.paused) {
				logPlayback('interruption-resume', 'resuming after audio session restored');
				this.resume();
			}
			return;
		}
		this.sessionChangedAt = now;
		// State undefined (iOS 18.x): a change next to a fresh system pause is the
		// interruption starting. Once one is known, a later change while the element
		// is still paused is the end (AirPods back in, before iOS resumes it itself).
		if ((state === 'interrupted' && (!this.audio.paused || recentPause)) || (!state && this.audio.paused && recentPause)) {
			// Some versions fire 'pause' themselves just before reporting the interruption.
			this.markInterrupted();
			if (!this.audio.paused) this.audio.pause();
		}
	};
}
