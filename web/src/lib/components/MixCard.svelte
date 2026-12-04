<script lang="ts">
	// Daily Mix / Discover Weekly card: a photo collage with the mix name stamped
	// on it, like Spotify's daily-mix artwork.
	import Icon from "./Icon.svelte";
	import { hue } from "../format";

	let {
		title,
		subtitle,
		label,
		number = "",
		images = [],
		onclick,
		onplay,
	}: {
		title: string;
		subtitle?: string;
		label: string;
		number?: string;
		images?: string[];
		onclick?: () => void;
		onplay?: () => void;
	} = $props();
</script>

<div class="mix">
	<div
		class="cover"
		role="button"
		tabindex="0"
		style:--h={hue(title)}
		aria-label={title}
		onclick={() => onclick?.()}
		onkeydown={(e) => {
			if (e.key === "Enter" || e.key === " ") {
				e.preventDefault();
				onclick?.();
			}
		}}
	>
		{#if images.length}
			<div
				class="collage"
				style:grid-template-columns={images.length === 1 ? "1fr" : "1fr 1fr"}
			>
				{#each images.slice(0, 4) as src, i (i)}
					<img
						{src}
						alt=""
						loading="lazy"
						onerror={(e) => e.currentTarget.remove()}
					/>
				{/each}
			</div>
		{:else}
			<span class="glyph"><Icon name="radio" size={40} /></span>
		{/if}

		<span class="badge">
			<span class="label">{label}</span>
			{#if number}<span class="num">{number}</span>{/if}
		</span>

		{#if onplay}
			<button
				class="play"
				aria-label="Play {title}"
				onclick={(e) => {
					e.preventDefault();
					e.stopPropagation();
					onplay();
				}}><Icon name="play" size={18} /></button
			>
		{/if}
	</div>
	<div class="meta">
		<button class="title" type="button" onclick={() => onclick?.()}>{title}</button>
		{#if subtitle}<span class="subtitle">{subtitle}</span>{/if}
	</div>
</div>

<style>
	.mix {
		min-width: 0;
	}
	.cover {
		position: relative;
		display: block;
		aspect-ratio: 1;
		border-radius: 8px;
		overflow: hidden;
		background: linear-gradient(
			145deg,
			hsl(var(--h) 32% 34%),
			hsl(calc(var(--h) + 40) 34% 16%)
		);
		box-shadow:
			0 0 0 0.5px var(--hairline),
			0 6px 18px rgb(0 0 0 / 0.16);
		transition:
			transform 0.3s cubic-bezier(0.2, 0.8, 0.2, 1),
			box-shadow 0.3s ease;
	}
	@media (hover: hover) {
		.mix:hover .cover {
			transform: translateY(-3px);
			box-shadow:
				0 0 0 0.5px var(--hairline),
				0 12px 28px rgb(0 0 0 / 0.22);
		}
	}

	.collage {
		position: absolute;
		inset: 0;
		display: grid;
		grid-auto-rows: 1fr;
	}
	.collage img {
		width: 100%;
		height: 100%;
		object-fit: cover;
		display: block;
	}

	.glyph {
		position: absolute;
		inset: 0;
		display: grid;
		place-items: center;
		color: hsl(var(--h) 25% 68% / 0.85);
	}

	/* Readability scrim under the stamped name. */
	.cover::after {
		content: "";
		position: absolute;
		inset: 55% 0 0;
		background: linear-gradient(to top, rgb(0 0 0 / 0.55), transparent);
		pointer-events: none;
	}

	.badge {
		position: absolute;
		left: 8px;
		bottom: 6px;
		z-index: 1;
		display: flex;
		flex-direction: column;
		line-height: 1;
		color: #fff;
		text-shadow: 0 1px 6px rgb(0 0 0 / 0.55);
	}
	.label {
		font-size: 10px;
		font-weight: 700;
		letter-spacing: 0.02em;
	}
	.num {
		font-size: 26px;
		font-weight: 800;
		letter-spacing: -0.04em;
		margin-top: 2px;
	}

	.play {
		position: absolute;
		right: 8px;
		bottom: 6px;
		z-index: 1;
		width: 32px;
		height: 32px;
		border-radius: 50%;
		display: grid;
		place-items: center;
		padding: 0;
		border: 0.5px solid rgb(255 255 255 / 0.2);
		background: rgb(30 30 32 / 0.75);
		color: #fff;
		opacity: 0;
		transform: translateY(6px);
		transition:
			opacity 0.15s ease,
			transform 0.15s ease,
			background 0.15s ease;
	}
	.play :global(svg) {
		margin-left: 2px;
	}
	.cover:hover .play,
	.cover:focus-visible .play {
		opacity: 1;
		transform: none;
	}
	.play:hover {
		background: var(--accent);
		border-color: transparent;
		transform: scale(1.08);
	}

	.meta {
		padding-top: 8px;
		display: flex;
		flex-direction: column;
		gap: 2px;
		min-width: 0;
		font-size: 13px;
		line-height: 1.35;
	}
	.title {
		padding: 0;
		border: 0;
		background: none;
		font: inherit;
		font-weight: 500;
		text-align: left;
		color: var(--text);
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		cursor: pointer;
	}
	.title:hover {
		text-decoration: underline;
	}
	.subtitle {
		display: -webkit-box;
		color: var(--text-2);
		overflow: hidden;
		text-overflow: ellipsis;
		-webkit-box-orient: vertical;
		-webkit-line-clamp: 2;
		line-clamp: 2;
	}
</style>
