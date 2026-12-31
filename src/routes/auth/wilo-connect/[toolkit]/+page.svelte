<script lang="ts">
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/stores';
	import { user } from '$lib/stores';
	import { getSessionUser } from '$lib/apis/auths';
	import { connectWilo, WILO_TOOLKITS, type WiloToolkit } from '$lib/apis/chats';
	import Spinner from '$lib/components/common/Spinner.svelte';

	let toolkit: WiloToolkit;
	let owner = '';
	let ready = false;
	let busy = false;
	let error = '';
	const mismatch = 'Akun di browser berbeda. Masuk dengan akun yang kamu pakai di aplikasi Wilo, lalu coba lagi.';

	onMount(() => {
		toolkit = $page.params.toolkit as WiloToolkit;
		owner = $page.url.searchParams.get('user_id') ?? '';
		if (!Object.hasOwn(WILO_TOOLKITS, toolkit) || !/^[\w-]{1,128}$/.test(owner)) {
			error = 'Tautan tidak valid. Buka lagi dari aplikasi Wilo.';
			return;
		}
		const continuation = `/auth/wilo-connect/${toolkit}?user_id=${owner}`;
		if (!$user) {
			sessionStorage.setItem('auth:continue', continuation);
			void goto('/auth?redirect=' + encodeURIComponent(continuation));
			return;
		}
		sessionStorage.removeItem('auth:continue');
		if ($user.id !== owner) error = mismatch;
		else ready = true;
	});

	function allowed(url: URL) {
		if (url.username || url.password || url.hash || !url.searchParams.get('state')) return false;
		if (toolkit !== 'erp') {
			return url.origin === 'https://accounts.google.com' && url.pathname === '/o/oauth2/v2/auth';
		}
		// The server also matches the configured ERP issuer, endpoint, scope and callback.
		const local = ['localhost', '127.0.0.1', '[::1]'];
		return url.pathname === '/oauth/authorize' && (
			url.origin === 'https://core.wilopocargo.com' ||
			(local.includes(location.hostname) && local.includes(url.hostname) && url.protocol === 'http:')
		);
	}

	async function connect() {
		if (busy || !ready) return;
		busy = true;
		try {
			// Another tab can switch accounts between rendering the consent and clicking it.
			const token = localStorage.token;
			if (!token || $user?.id !== owner || (await getSessionUser(token))?.id !== owner) {
				error = mismatch;
				return;
			}
			// Start OAuth here, not in the native HTTP client: the callback needs this browser's state cookie.
			const { redirect_url } = await connectWilo(token, toolkit);
			const destination = new URL(redirect_url);
			if (!allowed(destination) || localStorage.token !== token) throw new Error();
			location.assign(destination.href);
		} catch (cause) {
			error = cause instanceof Error && cause.cause === 409
				? 'Status akses sudah berubah. Kembali ke aplikasi Wilo untuk memeriksanya.'
				: 'Akun belum bisa dihubungkan. Kembali ke aplikasi Wilo dan coba lagi.';
		}
	}
</script>

<svelte:head>
	<title>Hubungkan akun kerja · Wilo</title>
	<meta name="referrer" content="no-referrer" />
</svelte:head>

<main class="min-h-dvh flex items-center justify-center bg-base-0 text-base-1000 dark:bg-base-1000 dark:text-base-0 p-6">
	<div class="w-full max-w-sm space-y-4 text-center">
		<h1 class="text-xl font-semibold">Hubungkan akun kerja</h1>
		{#if error}
			<p role="alert">{error}</p>
		{:else if ready}
			<p class="break-words">Akun Wilo: <strong>{$user?.email}</strong></p>
			<p>Pilih akun {WILO_TOOLKITS[toolkit]} kantor kamu. Setelah memberi izin, kembali ke aplikasi Wilo.</p>
			<button
				class="min-h-12 rounded-full bg-base-1000 px-6 py-3 text-base-0 dark:bg-base-0 dark:text-base-1000 disabled:opacity-60"
				disabled={busy}
				on:click={connect}
			>
				{busy ? 'Membuka…' : `Hubungkan ${WILO_TOOLKITS[toolkit]}`}
			</button>
		{:else}
			<div role="status" aria-label="Memeriksa akun"><Spinner className="mx-auto size-5" /></div>
		{/if}
	</div>
</main>
