<script lang="ts">
	import { getContext } from 'svelte';
	import Modal from '$lib/components/common/Modal.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';
	import {
		datasetStatusLabels,
		decideInboxDataset,
		type DatasetAccessDecision,
		type DatasetInboxItem
	} from '$lib/apis/notifications/inbox';

	export let item: DatasetInboxItem;
	export let onClose: () => void;
	export let onDecision: () => void;

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');
	let status = item.data.status;
	let busy = false;
	let decisionError = false;
	let closeButton: HTMLButtonElement;
	$: canDecide = item.event_type === 'dataset.requested' && status === 'pending';

	// $i18n.t('Read records')
	// $i18n.t('Update records')
	// $i18n.t('Delete records')
	const scopedOperations = [
		['select', 'Read records'],
		['update', 'Update records'],
		['delete', 'Delete records']
	] as const;
	const buttonClass =
		'min-h-9 rounded-lg px-3 py-1.5 text-xs font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-500 aria-disabled:opacity-60';

	const close = () => {
		if (!busy) onClose();
	};

	const decide = async (decision: DatasetAccessDecision) => {
		if (!canDecide || busy) return;
		busy = true;
		decisionError = false;
		try {
			status = await decideInboxDataset(item.id, decision);
		} catch {
			decisionError = true;
			return;
		} finally {
			busy = false;
		}
		closeButton?.focus();
		onDecision();
	};
</script>

<Modal size="sm" ariaLabel={$i18n.t('Wilopo Sites dataset access')} onRequestClose={close}>
	<div class="max-h-[calc(100dvh-2rem)] overflow-y-auto p-5 text-sm text-base-800 dark:text-base-200">
		<div class="flex items-center justify-between gap-3">
			<h2 class="font-medium text-base-900 dark:text-base-100">
				{$i18n.t('Wilopo Sites dataset access')}
			</h2>
			<button
				bind:this={closeButton}
				type="button"
				aria-label={$i18n.t('Close')}
				aria-disabled={busy}
				class="{buttonClass} hover:bg-base-100 dark:hover:bg-base-850"
				on:click={close}
			>
				<XMark className="size-4" />
			</button>
		</div>

		<dl class="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1 text-xs">
			<dt class="font-medium">{$i18n.t('App')}</dt>
			<dd class="wrap-anywhere"><bdi>{item.data.slug}</bdi></dd>
			<dt class="font-medium">{$i18n.t('App owner')}</dt>
			<dd class="wrap-anywhere"><bdi>{item.data.app_owner}</bdi></dd>
			<dt class="font-medium">{$i18n.t('Dataset')}</dt>
			<dd class="wrap-anywhere"><bdi>{item.data.name}</bdi></dd>
			<dt class="font-medium">{$i18n.t('Dataset ID')}</dt>
			<dd class="wrap-anywhere font-mono"><bdi>{item.data.dataset_id}</bdi></dd>
			<dt class="font-medium">{$i18n.t('Status')}</dt>
			<dd aria-live="polite">{$i18n.t(datasetStatusLabels[status])}</dd>
		</dl>

		{#if canDecide}
			<p class="mt-4 rounded-lg bg-amber-50 p-3 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-200">
				{$i18n.t(
					"The app's authors control its code. The app can use these permissions on behalf of the listed viewers. Approve only if you trust the app and the viewers."
				)}
			</p>
		{:else if status === 'stale'}
			<p role="alert" class="mt-4 text-xs">
				{$i18n.t('This request is no longer pending. Review any newer request in Notifications.')}
			</p>
		{/if}

		<h3 class="mt-4 text-xs font-medium">{$i18n.t('Permissions')}</h3>
		<ul class="mt-1 list-disc space-y-1 ps-5 text-xs">
			{#if item.data.permissions.insert}
				<li>{$i18n.t('Add records')}</li>
			{/if}
			{#each scopedOperations as [operation, label] (operation)}
				{@const scope = item.data.permissions[operation]}
				{#if scope}
					<li>
						{$i18n.t(label)}:
						{scope === 'all'
							? $i18n.t('All records')
							: $i18n.t('Only records the current viewer created')}
					</li>
				{/if}
			{/each}
		</ul>

		<h3 class="mt-4 text-xs font-medium">{$i18n.t('Viewers')}</h3>
		<ul class="mt-1 list-disc space-y-1 ps-5 text-xs">
			{#each item.data.viewers as viewer (viewer)}
				<li class="wrap-anywhere"><bdi>{viewer}</bdi></li>
			{/each}
		</ul>

		{#if canDecide}
			{#if decisionError}
				<p role="alert" class="mt-4 text-xs text-red-700 dark:text-red-300">
					{$i18n.t('Could not save the dataset access decision. Try again.')}
				</p>
			{/if}
			<div class="mt-4 flex flex-wrap items-center justify-end gap-2">
				<div role="status" class="me-auto text-xs">{busy ? $i18n.t('Saving...') : ''}</div>
				<button
					type="button"
					aria-disabled={busy}
					class="{buttonClass} bg-base-100 hover:bg-base-200 dark:bg-base-850 dark:hover:bg-base-800"
					on:click={() => decide('reject')}>{$i18n.t('Reject')}</button
				>
				<button
					type="button"
					aria-disabled={busy}
					class="{buttonClass} bg-base-900 text-base-0 hover:bg-base-1000 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
					on:click={() => decide('approve')}>{$i18n.t('Approve')}</button
				>
			</div>
		{/if}
	</div>
</Modal>
