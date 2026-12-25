<script lang="ts">
	import { onMount } from 'svelte';
	import { setWiloDevice, type WiloPush } from '$lib/apis/chats';

	export let push: WiloPush;
	export let token: string;
	export let buttonClass: string;

	// A scope of its own, so this worker never controls a page of the app.
	const scope = '/wilo-push/';
	const supported = 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;

	let endpoint = ''; // Of this browser, once it has one.
	let pending = false;
	let error = '';

	$: on = push.devices.includes(endpoint);

	onMount(async () => {
		if (!supported) return;
		const worker = await navigator.serviceWorker.getRegistration(scope);
		const own = await worker?.pushManager.getSubscription();
		const key = String.fromCharCode(...new Uint8Array(own?.options.applicationServerKey ?? []));
		// One for an earlier key of this server gets nothing any more, so it counts as switched off.
		if (own && btoa(key).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '') === push.key)
			endpoint = own.endpoint;
	});

	async function change(worker: ServiceWorkerRegistration | undefined, wanted: boolean) {
		const old = await worker?.pushManager.getSubscription();
		if (!wanted) {
			if (old) push = (await setWiloDevice(token, old.endpoint, false)).push ?? { ...push, devices: [] };
			await old?.unsubscribe();
			endpoint = '';
			return;
		}
		// An old one can belong to an earlier key of this server.
		await old?.unsubscribe();
		const device = await worker!.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: push.key });
		push = (await setWiloDevice(token, device.endpoint, true)).push ?? push;
		endpoint = device.endpoint;
	}

	async function toggle() {
		if (pending) return;
		pending = true;
		error = '';
		try {
			if (on) return await change(await navigator.serviceWorker.getRegistration(scope), false);
			const permission = await Notification.requestPermission();
			if (permission !== 'granted') {
				error =
					permission === 'denied'
						? 'Browser ini memblokir notifikasi. Izinkan dulu di pengaturan browser, lalu coba lagi.'
						: 'Notifikasi belum diizinkan. Coba lagi, lalu pilih izinkan.';
				return;
			}
			await navigator.serviceWorker.register(`/wilo-push.js?chat=${push.chat}`, { scope });
			await change(await activated(), true);
		} catch (cause) {
			error =
				cause instanceof Error && cause.cause === 400
					? cause.message
					: 'Notifikasi belum bisa diubah di perangkat ini. Coba lagi.';
		} finally {
			pending = false;
		}
	}

	// `navigator.serviceWorker.ready` waits for a worker that controls this page, and this one never does.
	async function activated() {
		const worker = await navigator.serviceWorker.getRegistration(scope);
		const next = worker?.installing ?? worker?.waiting;
		if (worker && !worker.active && next) {
			await new Promise<void>((done) =>
				next.addEventListener('statechange', () => next.state === 'activated' && done())
			);
		}
		return worker;
	}
</script>

<div data-testid="wilo-notifications">
	<div class="flex items-center justify-between gap-2">
		<h3 class="font-medium">Notifikasi di perangkat ini</h3>
		{#if supported}
			<button
				type="button"
				role="switch"
				aria-label="Notifikasi di perangkat ini"
				aria-checked={on}
				class="{buttonClass} shrink-0 border border-base-200 aria-disabled:opacity-50 dark:border-base-700"
				aria-disabled={pending}
				on:click={toggle}
			>
				{on ? 'Aktif' : 'Nonaktif'}
			</button>
		{/if}
	</div>
	<p class="mt-1 text-xs leading-relaxed text-base-600 dark:text-base-300">
		{#if supported}
			Untuk hal yang tidak bisa menunggu besok, Senin–Sabtu pukul 08.00–17.00 WIB, paling banyak tiga kali sehari.
			Notifikasinya hanya bilang ada kabar baru. Isinya ada di chat ini.
		{:else}
			Browser ini belum mendukung notifikasi. Di iPhone, tambahkan aplikasi ini ke layar utama, lalu buka dari sana.
		{/if}
	</p>
	{#if error}<p role="alert" class="mt-1 text-xs text-red-600 dark:text-red-400">{error}</p>{/if}
</div>
