<script lang="ts">
	import { onMount } from "svelte";
	import { toast } from "svelte-sonner";
	import PlayIcon from "@lucide/svelte/icons/play";
	import SquareIcon from "@lucide/svelte/icons/square";
	import RefreshCwIcon from "@lucide/svelte/icons/refresh-cw";
	import Volume2Icon from "@lucide/svelte/icons/volume-2";
	import VolumeXIcon from "@lucide/svelte/icons/volume-x";
	import { Badge } from "$lib/components/ui/badge";
	import { Button } from "$lib/components/ui/button";
	import * as Select from "$lib/components/ui/select";
	import { Slider } from "$lib/components/ui/slider";
	import { Toaster } from "$lib/components/ui/sonner";
	import { cn } from "$lib/utils";

	type Speaker = { ip: string; name: string };
	type Track = {
		title: string;
		artist: string;
		album: string | null;
		year: string | null;
		art: string | null;
		url: string | null;
	};
	type Status = {
		state: "idle" | "starting" | "streaming";
		speaker: Speaker | null;
		uptime: number | null;
		level: number | null;
		silence_dbfs: number;
		silent_for: number | null;
		silence_minutes: number;
		now_playing: Track | null;
		recognizing: boolean;
		stop_reason: string | null;
		volume: { volume: number; mute: boolean } | null;
	};

	const METER_FLOOR = -60; // dBFS shown as an empty meter

	let status = $state<Status | null>(null);
	let speakers = $state<Speaker[]>([]);
	let selectedIp = $state(localStorage.getItem("speaker") ?? "");
	let volume = $state(0);
	let muted = $state(false);
	let pending = $state(false);
	let searching = $state(false);
	let offline = $state(false);
	let volumeHeldUntil = 0; // Ignore polled volume briefly after a local change

	const live = $derived(status !== null && status.state !== "idle");
	const track = $derived(status?.now_playing ?? null);
	const speakerItems = $derived(speakers.map((s) => ({ value: s.ip, label: s.name })));
	const selectedName = $derived(
		speakers.find((s) => s.ip === selectedIp)?.name ?? status?.speaker?.name ?? ""
	);
	const meter = $derived(levelToPercent(status?.level ?? null));
	const threshold = $derived(levelToPercent(status?.silence_dbfs ?? null));

	function levelToPercent(dbfs: number | null): number {
		if (dbfs === null) return 0;
		return Math.max(0, Math.min(100, ((dbfs - METER_FLOOR) / -METER_FLOOR) * 100));
	}

	function clock(seconds: number | null): string {
		if (seconds === null) return "";
		const h = Math.floor(seconds / 3600);
		const m = Math.floor((seconds % 3600) / 60);
		const s = String(seconds % 60).padStart(2, "0");
		return h ? `${h}:${String(m).padStart(2, "0")}:${s}` : `${m}:${s}`;
	}

	async function api<T>(path: string, body?: object): Promise<T> {
		const res = await fetch(`/api/${path}`, {
			method: body ? "POST" : "GET",
			headers: body ? { "Content-Type": "application/json" } : undefined,
			body: body ? JSON.stringify(body) : undefined,
		});
		if (!res.ok) {
			const detail = await res.json().then((j) => j.detail).catch(() => res.statusText);
			throw new Error(typeof detail === "string" ? detail : res.statusText);
		}
		return res.json();
	}

	async function poll() {
		const query = selectedIp ? `?ip=${encodeURIComponent(selectedIp)}` : "";
		try {
			status = await api<Status>(`status${query}`);
			offline = false;
		} catch {
			offline = true;
			return;
		}
		if (status.speaker && status.state !== "idle") selectedIp = status.speaker.ip;
		if (status.volume && Date.now() > volumeHeldUntil) {
			volume = status.volume.volume;
			muted = status.volume.mute;
		}
	}

	async function findSpeakers(refresh = false) {
		searching = true;
		try {
			speakers = await api<Speaker[]>(`speakers${refresh ? "?refresh=true" : ""}`);
			if (!speakers.some((s) => s.ip === selectedIp) && speakers.length) {
				selectedIp = speakers[0].ip;
			}
			if (refresh) toast.success(`Found ${speakers.length} speaker${speakers.length === 1 ? "" : "s"}`);
		} catch (e) {
			toast.error(`Couldn't find speakers: ${(e as Error).message}`);
		} finally {
			searching = false;
		}
	}

	async function toggleStream() {
		pending = true;
		try {
			if (live) {
				await api("stop", {});
			} else {
				if (!selectedIp) throw new Error("Pick a speaker first");
				await api("start", { ip: selectedIp });
			}
			await poll();
		} catch (e) {
			toast.error((e as Error).message);
		} finally {
			pending = false;
		}
	}

	async function setVolume(body: { volume?: number; mute?: boolean }) {
		volumeHeldUntil = Date.now() + 3000;
		try {
			const v = await api<{ volume: number; mute: boolean }>("volume", { ip: selectedIp, ...body });
			volume = v.volume;
			muted = v.mute;
		} catch (e) {
			toast.error(`Couldn't change volume: ${(e as Error).message}`);
		}
	}

	function selectSpeaker(ip: string) {
		selectedIp = ip;
		localStorage.setItem("speaker", ip);
		poll();
	}

	onMount(() => {
		findSpeakers();
		poll();
		const timer = setInterval(poll, 2000);
		const onVisible = () => document.visibilityState === "visible" && poll();
		document.addEventListener("visibilitychange", onVisible);
		return () => {
			clearInterval(timer);
			document.removeEventListener("visibilitychange", onVisible);
		};
	});

	const nowPlayingTitle = $derived.by(() => {
		if (track) return track.title;
		if (!live) return "Not streaming";
		if (status?.state === "starting") return "Starting up";
		if (status?.silent_for) return "Quiet";
		return "Listening";
	});

	const nowPlayingDetail = $derived.by(() => {
		if (track) return track.artist;
		if (!live) return "Put a record on, pick a speaker, and start.";
		if (status?.state === "starting") return `Connecting to ${selectedName || "Sonos"}`;
		if (status?.silent_for) {
			const min = Math.floor(status.silent_for / 60);
			return `No sound for ${min ? `${min} min` : `${status.silent_for} s`}. Stops after ${status.silence_minutes} min.`;
		}
		return status?.recognizing ? "Identifying the song" : "The song name appears in a few seconds.";
	});

	const autoStopNote = $derived(
		!live && status?.stop_reason && !["Stopped", "Controller shut down"].includes(status.stop_reason)
			? status.stop_reason
			: null
	);
</script>

<Toaster theme="dark" position="top-center" />

<main
	class="mx-auto flex min-h-dvh w-full max-w-5xl flex-col gap-6 px-5 pt-[max(1.25rem,env(safe-area-inset-top))] pb-[max(1.5rem,env(safe-area-inset-bottom))] md:grid md:min-h-0 md:grid-cols-2 md:content-center md:gap-12 md:px-10 md:py-16"
>
	<header class="flex items-center justify-between gap-4 md:col-span-2">
		<h1 class="wordmark text-lg">TurnTabler</h1>
		{#if offline}
			<Badge variant="destructive">Can't reach TurnTabler</Badge>
		{:else if status}
			<Badge variant={live ? "default" : "secondary"} class="h-7 gap-2 px-3 text-sm">
				{#if live}<span class={cn("size-2 rounded-full bg-primary-foreground", status.state === "starting" && "animate-pulse")}></span>{/if}
				{status.state === "streaming" ? `Streaming ${clock(status.uptime)}` : status.state === "starting" ? "Starting" : "Idle"}
			</Badge>
		{/if}
	</header>

	<section class="flex flex-col items-center gap-5" aria-label="Now playing">
		<div class={cn("record", live && "spinning")} aria-hidden="true">
			<div class="label">
				{#if track?.art}
					<img src={track.art} alt="" class="size-full object-cover" />
				{:else}
					<span class="label-text wordmark top-[22%] text-[0.7rem]">TurnTabler</span>
					<span class="label-text bottom-[24%] text-[0.65rem]">33⅓ RPM</span>
				{/if}
			</div>
		</div>

		<div class="flex w-full flex-col gap-1.5" aria-live="polite">
			<h2 class="title text-2xl leading-tight text-balance md:text-4xl">
				{#if track?.url}
					<a href={track.url} target="_blank" rel="noreferrer" class="underline-offset-4 hover:underline">{nowPlayingTitle}</a>
				{:else}
					{nowPlayingTitle}
				{/if}
			</h2>
			<p class="text-base text-muted-foreground md:text-lg">{nowPlayingDetail}</p>
			{#if track?.album}
				<p class="text-sm text-muted-foreground">{track.album}{track.year ? `, ${track.year}` : ""}</p>
			{/if}
		</div>
	</section>

	<section class="mt-auto flex flex-col gap-5 md:mt-0 md:self-center" aria-label="Controls">
		<div class="flex flex-col gap-2">
			<div class="relative h-1.5 w-full overflow-hidden rounded-full bg-muted" role="meter" aria-label="Input level" aria-valuemin={METER_FLOOR} aria-valuemax={0} aria-valuenow={status?.level ?? METER_FLOOR}>
				<div class="h-full rounded-full bg-primary transition-[width] duration-700 ease-out" style:width="{meter}%"></div>
				<div class="absolute inset-y-0 w-px bg-foreground/40" style:left="{threshold}%" title="Silence threshold"></div>
			</div>
			<p class="flex justify-between text-xs text-muted-foreground">
				<span>Input level</span>
				<span>{live && status?.level !== null && status?.level !== undefined ? `${status.level.toFixed(0)} dB` : "No signal"}</span>
			</p>
		</div>

		<div class="flex flex-col gap-2">
			<span id="speaker-label" class="text-sm text-muted-foreground">Play on</span>
			<div class="flex gap-2">
				<Select.Root type="single" items={speakerItems} value={selectedIp} onValueChange={selectSpeaker} disabled={live}>
					<Select.Trigger size="lg" class="min-w-0 flex-1" aria-labelledby="speaker-label">
						{selectedName || (searching ? "Looking for speakers" : "Pick a speaker")}
					</Select.Trigger>
					<Select.Content>
						<Select.Group>
							{#each speakers as s (s.ip)}
								<Select.Item value={s.ip} label={s.name} class="py-3 text-base">{s.name}</Select.Item>
							{/each}
						</Select.Group>
					</Select.Content>
				</Select.Root>
				<Button variant="outline" size="icon-xl" onclick={() => findSpeakers(true)} disabled={searching || live} aria-label="Find speakers again">
					<RefreshCwIcon class={cn(searching && "animate-spin")} />
				</Button>
			</div>
		</div>

		<div class="flex flex-col gap-1">
			<span id="volume-label" class="flex justify-between text-sm text-muted-foreground">
				<span>Volume</span><span class="tabular-nums">{status?.volume ? (muted ? "Muted" : volume) : ""}</span>
			</span>
			<div class="flex items-center gap-3">
				<Button
					variant={muted ? "secondary" : "ghost"}
					size="icon-xl"
					aria-pressed={muted}
					aria-label={muted ? "Unmute" : "Mute"}
					disabled={!status?.volume}
					onclick={() => setVolume({ mute: !muted })}
				>
					{#if muted}<VolumeXIcon />{:else}<Volume2Icon />{/if}
				</Button>
				<Slider
					type="single"
					bind:value={volume}
					max={100}
					step={1}
					disabled={!status?.volume}
					aria-labelledby="volume-label"
					onValueChange={() => (volumeHeldUntil = Date.now() + 3000)}
					onValueCommit={(v) => setVolume({ volume: v })}
				/>
			</div>
		</div>

		<div class="flex flex-col gap-3">
			<Button size="xl" variant={live ? "secondary" : "default"} class="w-full" onclick={toggleStream} disabled={pending || offline || (!live && !selectedIp)}>
				{#if live}<SquareIcon data-icon="inline-start" />Stop streaming{:else}<PlayIcon data-icon="inline-start" />Start streaming{/if}
			</Button>
			{#if autoStopNote}
				<p class="text-center text-sm text-muted-foreground">{autoStopNote}</p>
			{/if}
		</div>
	</section>
</main>

<style>
	.wordmark {
		font-stretch: 125%;
		font-weight: 800;
		letter-spacing: -0.01em;
	}

	.title {
		font-stretch: 112%;
		font-weight: 700;
		letter-spacing: -0.02em;
	}

	/* The record: pressed grooves, a light sheen, the label in the middle. */
	.record {
		position: relative;
		display: grid;
		place-items: center;
		width: min(68vw, 24rem, 38dvh);
		aspect-ratio: 1;
		border-radius: 50%;
		background:
			conic-gradient(from 30deg, transparent 0 12%, oklch(1 0 0 / 7%) 18%, transparent 26% 62%, oklch(1 0 0 / 5%) 68%, transparent 76%),
			repeating-radial-gradient(circle, var(--vinyl) 0 2px, var(--vinyl-groove) 2.5px 3px, var(--vinyl) 3.5px 4px);
		box-shadow:
			0 0 0 1px oklch(1 0 0 / 6%),
			0 24px 60px -20px oklch(0 0 0 / 70%);
	}

	.label {
		position: relative;
		display: grid;
		place-items: center;
		width: 38%;
		aspect-ratio: 1;
		overflow: hidden;
		border-radius: 50%;
		background: var(--primary);
		box-shadow: 0 0 0 6px var(--vinyl);
	}

	.label-text {
		position: absolute;
		color: var(--primary-foreground);
	}

	/* Spindle hole */
	.label::after {
		content: "";
		position: absolute;
		width: 7%;
		aspect-ratio: 1;
		border-radius: 50%;
		background: var(--background);
	}

	/* The grooves keep still; the sheen is fixed light, so only the label and art turn. */
	.spinning .label {
		animation: turn 1.8s linear infinite; /* 33 1/3 rpm */
	}

	@keyframes turn {
		to {
			transform: rotate(360deg);
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.spinning .label {
			animation: none;
		}
	}
</style>
