<script module lang="ts">
	interface MarqueeSnapshot {
		text: string;
		progress: number;
		inDelay: boolean;
		delayRemaining: number;
	}

	const syncListeners = new Map<string, Set<(snap: MarqueeSnapshot) => void>>();

	// The receiving title can mount after the outgoing title releases its animation.
	const pendingSync = new Map<string, MarqueeSnapshot>();

	function publishSync(key: string, snap: MarqueeSnapshot) {
		const listeners = syncListeners.get(key);
		if (!listeners?.size) {
			pendingSync.set(key, snap);
			return;
		}
		for (const fn of listeners) fn(snap);
	}
</script>

<script lang="ts">
	import { untrack } from "svelte";

	let {
		text,
		class: className = "",
		delayMs = 2500,
		speed = 34,
		gap = 48,
		syncKey = "",
		active = true,
	}: {
		text: string;
		class?: string;
		delayMs?: number;
		speed?: number;
		gap?: number;
		syncKey?: string;
		active?: boolean;
	} = $props();

	let containerEl = $state<HTMLElement | null>(null);
	let trackEl = $state<HTMLElement | null>(null);
	let itemEl = $state<HTMLElement | null>(null);

	let containerWidth = $state(0);
	let itemWidth = $state(0);
	let scrolling = $state(false);
	let reducedMotion = $state(false);
	let pageVisible = $state(false);

	const overflowing = $derived(
		active && pageVisible && !reducedMotion &&
			containerWidth > 0 &&
			itemWidth > containerWidth + 1,
	);

	$effect(() => {
		const updateVisibility = () => (pageVisible = !document.hidden);
		updateVisibility();
		document.addEventListener("visibilitychange", updateVisibility);
		return () => document.removeEventListener("visibilitychange", updateVisibility);
	});

	$effect(() => {
		const mq = window.matchMedia("(prefers-reduced-motion: reduce)");
		const update = () => (reducedMotion = mq.matches);
		update();
		mq.addEventListener("change", update);
		return () => mq.removeEventListener("change", update);
	});

	$effect(() => {
		const c = containerEl;
		const item = itemEl;
		if (!c || !item) return;

		const measure = () => {
			containerWidth = c.clientWidth;
			itemWidth = item.offsetWidth;
		};
		measure();

		const ro = new ResizeObserver(measure);
		ro.observe(c);
		ro.observe(item);
		return () => ro.disconnect();
	});

	// Re-measure whenever the text prop changes.
	$effect(() => {
		void text;
		if (!containerEl || !itemEl) return;
		containerWidth = containerEl.clientWidth;
		itemWidth = itemEl.offsetWidth;
	});

	$effect(() => {
		const track = trackEl;
		const dist = itemWidth + gap;
		if (!overflowing || !track || dist <= gap) {
			scrolling = false;
			return;
		}

		let cancelled = false;
		let timer: ReturnType<typeof setTimeout> | undefined;
		let anim: Animation | undefined;
		const title = text;
		const key = syncKey;
		let delayEndsAt = 0;
		const duration = Math.max(2500, (dist / speed) * 1000);

		const startAnim = (offsetMs = 0) => {
			if (cancelled || !track) return;
			clearTimeout(timer);
			anim?.cancel();
			scrolling = true;
			anim = track.animate(
				[
					{ transform: "translate3d(0, 0, 0)" },
					{ transform: `translate3d(-${dist}px, 0, 0)` },
				],
				{ duration, easing: "linear" },
			);
			if (offsetMs > 0 && offsetMs < duration) {
				anim.currentTime = offsetMs;
			}
			anim.finished
				.then(() => {
					if (!cancelled) runCycle();
				})
				.catch(() => {
					// Cancelled during teardown or resize.
				});
		};

		const runCycle = (waitMs = delayMs) => {
			if (cancelled) return;
			clearTimeout(timer);
			anim?.cancel();
			anim = undefined;
			scrolling = false;
			delayEndsAt = performance.now() + waitMs;
			timer = setTimeout(() => startAnim(0), waitMs);
		};

		const onSync = (snap: MarqueeSnapshot) => {
			if (cancelled || snap.text !== title) return;
			if (snap.inDelay) {
				runCycle(Math.max(0, snap.delayRemaining));
			} else {
				startAnim(snap.progress * duration);
			}
		};

		const pending = key ? pendingSync.get(key) : undefined;
		if (pending?.text === title) untrack(() => onSync(pending));
		else untrack(() => runCycle());

		if (key) {
			pendingSync.delete(key);
			let set = syncListeners.get(key);
			if (!set) {
				set = new Set();
				syncListeners.set(key, set);
			}
			set.add(onSync);
		}

		return () => {
			cancelled = true;
			if (key) {
				const listeners = syncListeners.get(key);
				listeners?.delete(onSync);
				if (!listeners?.size) syncListeners.delete(key);
				const ct =
					anim && typeof anim.currentTime === "number"
						? anim.currentTime
						: 0;
				const inDelay = !anim || !scrolling;
				const delayRemaining = inDelay
					? Math.max(0, delayEndsAt - performance.now())
					: 0;
				publishSync(key, {
					text: title,
					progress: inDelay ? 0 : Math.min(1, Math.max(0, ct / duration)),
					inDelay,
					delayRemaining,
				});
			}
			clearTimeout(timer);
			anim?.cancel();
			scrolling = false;
		};
	});
</script>

<span
	class="marquee {className}"
	class:overflowing
	class:scrolling
	style:--marquee-gap="{gap}px"
	bind:this={containerEl}
>
	<span class="marquee-track" bind:this={trackEl}>
		<span class="marquee-item" bind:this={itemEl}>{text}</span>
		{#if overflowing}
			<span class="marquee-item" aria-hidden="true">{text}</span>
		{/if}
	</span>
</span>

<style>
	.marquee {
		display: block;
		width: 100%;
		max-width: 100%;
		overflow: hidden;
		white-space: nowrap;
		text-overflow: ellipsis;
	}
	.marquee.overflowing {
		text-overflow: clip;
		mask-image: linear-gradient(
			to right,
			#000 0%,
			#000 calc(100% - 18px),
			transparent 100%
		);
		-webkit-mask-image: linear-gradient(
			to right,
			#000 0%,
			#000 calc(100% - 18px),
			transparent 100%
		);
	}
	.marquee.overflowing.scrolling {
		mask-image: linear-gradient(
			to right,
			transparent 0%,
			#000 14px,
			#000 calc(100% - 14px),
			transparent 100%
		);
		-webkit-mask-image: linear-gradient(
			to right,
			transparent 0%,
			#000 14px,
			#000 calc(100% - 14px),
			transparent 100%
		);
	}
	.marquee-track {
		display: inline-flex;
		align-items: baseline;
		gap: var(--marquee-gap, 48px);
	}
	.marquee-item {
		display: inline-block;
		flex-shrink: 0;
	}
</style>
