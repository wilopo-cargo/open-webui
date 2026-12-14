<script lang="ts">
	import { getContext, onMount } from 'svelte';
	import { getChatTokenUsage, type ChatTokenCounts, type ChatTokenUsage } from '$lib/apis/chats';
	import Modal from '$lib/components/common/Modal.svelte';
	import ArrowPath from '$lib/components/icons/ArrowPath.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';

	export let chatId: string;
	export let onClose: () => void;

	const i18n = getContext('i18n');
	let usage: ChatTokenUsage | null = null;
	let request: AbortController | null = null;
	let failed = false;

	$: numberFormat = new Intl.NumberFormat($i18n.language);
	$: metrics = [
		['total_tokens', $i18n.t('Total')],
		['input_tokens', $i18n.t('Input')],
		['output_tokens', $i18n.t('Output')],
		['cached_tokens', $i18n.t('Cached input')]
	] as const;
	$: sources = {
		main: $i18n.t('Main chat'),
		subagent: $i18n.t('Sub-agent'),
		task: $i18n.t('Background task')
	};

	const refresh = async () => {
		if (request) return;
		const controller = new AbortController();
		request = controller;
		failed = false;

		try {
			const next = await getChatTokenUsage(localStorage.token, chatId, controller.signal);
			if (!controller.signal.aborted) usage = next;
		} catch {
			if (!controller.signal.aborted) failed = true;
		} finally {
			if (!controller.signal.aborted) request = null;
		}
	};

	onMount(() => {
		void refresh();
		return () => request?.abort();
	});
</script>

{#snippet counts(data: ChatTokenCounts, summary: boolean)}
	<dl class="grid grid-cols-2 gap-x-2 gap-y-3 min-[360px]:grid-cols-4">
		{#each metrics as [key, label] (key)}
			<div class="flex min-w-0 flex-col justify-between gap-0.5">
				<dt class="text-xs text-base-600 dark:text-base-300">{label}</dt>
				<dd
					class="tabular-nums [overflow-wrap:anywhere] {summary
						? 'text-lg font-semibold'
						: 'text-sm font-medium'}"
				>
					{data[key] == null ? '—' : numberFormat.format(data[key])}
				</dd>
			</div>
		{/each}
	</dl>
{/snippet}

<Modal size="sm" ariaLabel={$i18n.t('Token usage')} onRequestClose={onClose}>
	<div class="flex max-h-[calc(100dvh-2rem)] flex-col text-base-800 dark:text-base-100">
		<header class="flex shrink-0 items-center justify-between gap-3 py-2 ps-4 pe-2 sm:ps-5">
			<div class="min-w-0 space-y-1">
				<h2 class="text-sm font-semibold">{$i18n.t('Token usage')}</h2>
				<p class="text-xs text-base-600 dark:text-base-300">
					{$i18n.t(
						'Includes responses to your messages on all branches of this chat, plus its sub-agents and background tasks.'
					)}
				</p>
			</div>
			<button
				type="button"
				aria-label={$i18n.t('Close')}
				class="flex size-11 shrink-0 items-center justify-center rounded-xl text-base-600 hover:bg-base-100 focus-visible:outline focus-visible:outline-2 dark:text-base-300 dark:hover:bg-base-800"
				on:click={onClose}
			>
				<XMark className="size-5" />
			</button>
		</header>

		<div class="min-h-0 space-y-4 overflow-y-auto overscroll-contain px-4 pb-4 sm:px-5">
			{#if failed}
				<p role="alert" class="rounded-xl bg-red-50 px-3 py-2 text-sm text-red-800 dark:bg-red-950/40 dark:text-red-200">
					{usage
						? $i18n.t('Could not refresh token usage. Showing the last loaded counts.')
						: $i18n.t('Could not load token usage. Select Refresh to try again.')}
				</p>
			{/if}

			{#if usage}
				<div class="rounded-xl border border-base-100 bg-base-50 p-3 dark:border-base-800 dark:bg-base-850">
					{@render counts(usage, true)}
				</div>
				<p class="text-xs text-base-600 dark:text-base-300">
					{$i18n.t('Cached input is part of input. A dash means the count is unavailable.')}
				</p>

				{#if usage.partial || usage.legacy}
					<div class="space-y-1 rounded-xl bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
						<p class="font-semibold">{$i18n.t('Partial usage')}</p>
						<p>{$i18n.t('Some token counts are missing. Totals use only recorded counts.')}</p>
						{#if usage.legacy}
							<p>
								{$i18n.t('Background task counts may be missing for older chats or if tracking stopped.')}
							</p>
						{/if}
					</div>
				{/if}

				{#if usage.rows.length}
					<h3 class="text-sm font-semibold">{$i18n.t('Usage by model')}</h3>
					<ul class="divide-y divide-base-100 rounded-xl border border-base-100 dark:divide-base-800 dark:border-base-800">
						{#each usage.rows as row}
							<li class="space-y-2 p-3">
								<p dir="auto" class="text-sm font-medium [overflow-wrap:anywhere]">
									{row.model_id ?? '—'}
								</p>
								<p class="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-base-600 dark:text-base-300">
									<span class="rounded-md bg-base-100 px-1.5 py-0.5 dark:bg-base-800">
										{sources[row.source]}
									</span>
									{#if row.partial}<span>{$i18n.t('Partial usage')}</span>{/if}
								</p>
								{@render counts(row, false)}
							</li>
						{/each}
					</ul>
				{:else}
					<p class="py-3 text-center text-sm text-base-600 dark:text-base-300">
						{$i18n.t('Token usage not recorded')}
					</p>
				{/if}
			{:else if !failed}
				<p role="status" class="py-8 text-center text-sm text-base-600 dark:text-base-300">
					{$i18n.t('Loading…')}
				</p>
			{/if}
		</div>

		<footer class="flex shrink-0 justify-end border-t border-base-100 px-3 py-1 dark:border-base-800">
			<span role="status" class="sr-only">{usage && request ? $i18n.t('Loading…') : ''}</span>
			<button
				type="button"
				aria-disabled={!!request}
				class="flex min-h-11 items-center gap-2 rounded-xl px-3 text-sm font-medium hover:bg-base-100 focus-visible:outline focus-visible:outline-2 aria-disabled:opacity-60 dark:hover:bg-base-800"
				on:click={refresh}
			>
				<ArrowPath className={request ? 'size-4 motion-safe:animate-spin' : 'size-4'} />
				{$i18n.t('Refresh')}
			</button>
		</footer>
	</div>
</Modal>
