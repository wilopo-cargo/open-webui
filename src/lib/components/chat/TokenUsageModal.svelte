<script lang="ts">
	import { getContext, onMount } from 'svelte';
	import { getChatTokenUsage, type ChatTokenCounts, type ChatTokenUsage } from '$lib/apis/chats';
	import Modal from '$lib/components/common/Modal.svelte';
	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import ArrowPath from '$lib/components/icons/ArrowPath.svelte';
	import InfoCircle from '$lib/components/icons/InfoCircle.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';
	import { compactTokenCount } from './compactTokenCount';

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
	<dl class="grid grid-cols-2 gap-x-2 gap-y-3 @min-[23rem]:grid-cols-4">
		{#each metrics as [key, label] (key)}
			{@const value = data[key]}
			{@const exact = value == null ? '—' : numberFormat.format(value)}
			{@const compact = compactTokenCount(value)}
			<div class="flex min-w-0 flex-col justify-between gap-0.5">
				<dt class="text-xs text-base-600 dark:text-base-300">{label}</dt>
				<dd
					class="whitespace-nowrap tabular-nums {summary
						? 'text-lg font-semibold'
						: 'text-sm font-medium'}"
				>
					{#if compact}
						<Tooltip
							as="span"
							className="inline-block"
							content={exact}
							tippyOptions={{ trigger: 'mouseenter focusin click' }}
						>
							<button
								type="button"
								class="cursor-help rounded-sm focus-visible:outline focus-visible:outline-2"
								aria-label={exact}
							>
								{compact}
							</button>
						</Tooltip>
					{:else}
						{exact}
					{/if}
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
						'Includes replies to the chat owner across all branches, plus sub-agents and background tasks.'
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
				<div class="@container rounded-xl border border-base-100 bg-base-50 p-3 dark:border-base-800 dark:bg-base-850">
					{@render counts(usage, true)}
					{#if usage.partial || usage.legacy}
						<p class="mt-2 flex items-start gap-1.5 text-xs text-base-600 dark:text-base-300">
							<InfoCircle className="size-4 shrink-0" />
							{usage.legacy
								? $i18n.t('Totals may exclude older background tasks.')
								: $i18n.t('Some token counts are missing from these totals.')}
						</p>
					{/if}
				</div>
				<p class="text-xs text-base-600 dark:text-base-300">
					{$i18n.t('Cached input is part of input. A dash means the count is unavailable.')}
				</p>

				{#if usage.rows.length}
					<h3 class="text-sm font-semibold">{$i18n.t('Usage by model')}</h3>
					<ul class="divide-y divide-base-100 rounded-xl border border-base-100 dark:divide-base-800 dark:border-base-800">
						{#each usage.rows as row}
							<li class="@container space-y-2 p-3">
								<p class="flex flex-wrap items-baseline gap-x-2 text-xs text-base-600 dark:text-base-300">
									<span dir="auto" class="text-sm font-medium text-base-800 [overflow-wrap:anywhere] dark:text-base-100">
										{row.model_id ?? '—'}
									</span>
									<span>{sources[row.source]}</span>
									{#if row.partial}<span>· {$i18n.t('Partial')}</span>{/if}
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
