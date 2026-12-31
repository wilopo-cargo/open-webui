<script lang="ts">
	import { getContext, onDestroy, onMount } from 'svelte';
	import { getWiloThread, type WiloThread } from '$lib/apis/chats';
	import { socket } from '$lib/stores';
	import type { AppLayoutContext } from '$lib/types';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import Markdown from './Markdown.svelte';

	/** One job that Wilo handed to a thread. The card follows the first reply after this message. */
	export let threadId: string;
	export let after: string;
	export let title: string;

	const appLayout = getContext<AppLayoutContext | undefined>('appLayout');
	const labels = {
		running: 'Berjalan',
		waiting: 'Butuh kamu',
		done: 'Selesai',
		stopped: 'Dihentikan',
		failed: 'Gagal'
	};

	let thread: WiloThread | null = null;
	let gone = false;

	$: name = thread?.title ?? title;
	$: href = `/c/${threadId}`;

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
	<div class="flex min-w-0 items-center gap-2">
		{#if thread?.status === 'running' && !gone}
			<Spinner className="size-3.5 shrink-0" />
		{:else if thread?.status === 'waiting' && !gone}
			<span class="mx-0.75 size-1.5 shrink-0 rounded-full bg-yellow-500"></span>
		{/if}
		<span dir="auto" class="min-w-0 truncate text-base-900 dark:text-base-100">{name}</span>
		<span role="status" class="shrink-0 text-xs text-base-500 dark:text-base-400">
			{gone ? 'Sudah dihapus' : thread ? labels[thread.status] : ''}
		</span>
		{#if !gone}
			<a
				{href}
				class="ms-auto shrink-0 text-xs text-base-600 transition hover:text-base-900 dark:text-base-400 dark:hover:text-base-100"
				on:click={open}>Buka thread</a
			>
		{/if}
	</div>
	{#if thread?.result && !gone}
		<div class="markdown-prose-xs mt-1 max-w-none break-words text-base-600 dark:text-base-300">
			<Markdown
				id={`wilo-thread-${threadId}-${after}`}
				content={thread.result}
				allowHtml={false}
				allowEmbeds={false}
			/>
		</div>
	{/if}
</div>
