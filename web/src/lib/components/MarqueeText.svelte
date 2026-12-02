<script lang="ts">
	import { untrack } from "svelte";

	let {
		text,
		class: className = "",
		delayMs = 2500,
		speed = 34,
		gap = 48,
	}: {
		text: string;
		class?: string;
		delayMs?: number;
		speed?: number;
		gap?: number;
	} = $props();

	let containerEl = $state<HTMLElement | null>(null);
	let trackEl = $state<HTMLElement | null>(null);
	let itemEl = $state<HTMLElement | null>(null);

	let containerWidth = $state(0);
	let itemWidth = $state(0);
	let scrolling = $state(false);
	let reducedMotion = $state(false);

	const overflowing = $derived(
		!reducedMotion &&
			containerWidth > 0 &&
			itemWidth > containerWidth + 1,
	);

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

		const runCycle = () => {
			if (cancelled) return;
			scrolling = false;
			timer = setTimeout(() => {
				if (cancelled || !track) return;
				const duration = Math.max(2500, (dist / speed) * 1000);
				scrolling = true;
				anim = track.animate(
					[
						{ transform: "translate3d(0, 0, 0)" },
						{ transform: `translate3d(-${dist}px, 0, 0)` },
					],
					{ duration, easing: "linear" },
				);
				anim.finished
					.then(() => {
						if (!cancelled) runCycle();
					})
					.catch(() => {
						// Cancelled during teardown or resize.
					});
			}, delayMs);
		};

		// Start fresh on text/size change without tracking `scrolling`.
		untrack(runCycle);

		return () => {
			cancelled = true;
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
		will-change: transform;
	}
	.marquee-item {
		display: inline-block;
		flex-shrink: 0;
	}
</style>
