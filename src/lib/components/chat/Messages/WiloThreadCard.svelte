<script lang="ts">
	import { getContext, onDestroy, onMount } from 'svelte';
	import { getWiloThread, type WiloThread } from '$lib/apis/chats';
	import { socket } from '$lib/stores';
	import type { AppLayoutContext } from '$lib/types';
	import Badge from '$lib/components/common/Badge.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';

	/** One job that Wilo handed to a thread. Wilo posts the result itself, so the card only shows how it goes. */
	export let threadId: string;
	export let after: string;
	export let title: string;

	const appLayout = getContext<AppLayoutContext | undefined>('appLayout');
	const badges = {
		running: { type: 'info', content: 'Berjalan' },
		waiting: { type: 'warning', content: 'Butuh kamu' },
		done: { type: 'success', content: 'Selesai' },
		stopped: { type: 'muted', content: 'Dihentikan' },
		failed: { type: 'error', content: 'Gagal' }
	};

	let thread: WiloThread | null = null;
	let gone = false;

	$: name = thread?.title ?? title;
	$: href = `/c/${threadId}`;
	$: badge = gone ? { type: 'muted', content: 'Sudah dihapus' } : thread && badges[thread.status];

	const load = async () => {
		try {
			thread = await getWiloThread(localStorage.token, threadId, after);
		} catch (error) {
			// Anything else can pass, so the last state stays.
			gone = error instanceof Error && error.cause === 404;
		}
	};

	const onEvent = (event: any) => {
		if (event.chat_id === threadId && ['chat:active', 'chat:reload'].includes(event.data?.type))
			load();
	};

	// An event can get lost while the connection is down.
	const interval = setInterval(() => {
		if (!document.hidden && !gone && (!thread || ['running', 'waiting'].includes(thread.status)))
			load();
	}, 3000);

	const open = async (event: MouseEvent) => {
		if (!appLayout?.openPageTab || event.metaKey || event.ctrlKey) return;
		event.preventDefault();
		await load(); // Someone may have deleted it since.
		if (!gone) appLayout.openPageTab({ href, label: name });
	};

	onMount(() => {
		load();
		$socket?.on('events', onEvent);
	});
	onDestroy(() => {
		clearInterval(interval);
		$socket?.off('events', onEvent);
	});
</script>

<div
	class="my-1.5 w-full max-w-lg rounded-2xl border border-base-100 px-3 py-2.5 text-[0.90625rem] dark:border-base-800"
	data-testid="wilo-thread"
>
	<!-- Keeps its height while the state loads, so the chat does not jump. -->
	<div role="status" class="mb-1 flex h-4 items-center gap-1">
		{#if badge}
			<Badge {...badge} />
			{#if badge === badges.running}
				<Spinner className="size-3" />
			{/if}
		{/if}
	</div>
	<div class="flex min-w-0 items-center gap-2">
		<span dir="auto" class="min-w-0 truncate text-base-900 dark:text-base-100">{name}</span>
		{#if !gone}
			<a
				{href}
				class="ms-auto shrink-0 text-xs text-base-600 transition hover:text-base-900 dark:text-base-400 dark:hover:text-base-100"
				on:click={open}>Buka thread</a
			>
		{/if}
	</div>
</div>
