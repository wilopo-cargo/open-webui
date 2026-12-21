<script lang="ts">
	import { getContext } from 'svelte';
	import Modal from '$lib/components/common/Modal.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';
	import {
		accessStatusLabels,
		decideInboxAppAccess,
		type AppAccessDecision,
		type AppAccessInboxItem
	} from '$lib/apis/notifications/inbox';

	export let item: AppAccessInboxItem;
	export let onClose: () => void;
	export let onDecision: () => void;

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');
	const buttonClass =
		'min-h-11 rounded-lg px-3 py-2 text-sm font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-500 aria-disabled:opacity-60';
	let status = item.data.status;
	let busy = false;
	let error: 'viewer_limit' | 'editor_limit' | 'retry' | null = null;
	let closeButton: HTMLButtonElement;
	$: canDecide = item.event_type === 'app_access.requested' && status === 'pending';

	const close = () => {
		if (!busy) onClose();
	};

	const decide = async (decision: AppAccessDecision) => {
		if (!canDecide || busy) return;
		busy = true;
		error = null;
		try {
			const result = await decideInboxAppAccess(item.id, decision);
			if (result === 'viewer_limit' || result === 'editor_limit') {
				error = result;
				return;
			}
			status = result;
		} catch {
			error = 'retry';
			return;
		} finally {
			busy = false;
		}
		closeButton?.focus();
		onDecision();
	};
</script>

<Modal size="sm" ariaLabel={$i18n.t('App access')} onRequestClose={close}>
	<div class="max-h-[calc(100dvh-2rem)] overflow-y-auto p-5 text-sm text-base-800 dark:text-base-200">
		<header class="flex items-center justify-between gap-3">
			<h2 class="font-semibold text-base-900 dark:text-base-100">{$i18n.t('App access')}</h2>
			<button
				bind:this={closeButton}
				type="button"
				aria-label={$i18n.t('Close')}
				aria-disabled={busy}
				class="{buttonClass} min-w-11 hover:bg-base-100 dark:hover:bg-base-850"
				on:click={close}
			>
				<XMark className="size-4" />
			</button>
		</header>

		<dl class="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
			<dt class="font-medium">{$i18n.t('App')}</dt>
			<dd class="wrap-anywhere"><bdi>{item.data.title}</bdi></dd>
			{#if item.event_type === 'app_access.requested'}
				<dt class="font-medium">{$i18n.t('App slug')}</dt>
				<dd class="wrap-anywhere"><bdi>{item.data.slug}</bdi></dd>
				<dt class="font-medium">{$i18n.t('Requested by')}</dt>
				<dd class="wrap-anywhere"><bdi>{item.data.requester}</bdi></dd>
			{/if}
			<dt class="font-medium">
				{#if item.event_type === 'app_access.changed'}
					{$i18n.t('New role')}
				{:else if item.event_type === 'app_access.revoked'}
					{$i18n.t('Previous role')}
				{:else}
					{$i18n.t('Requested role')}
				{/if}
			</dt>
			<dd>{item.data.requested_role === 'editor' ? $i18n.t('Editor') : $i18n.t('Viewer')}</dd>
			<dt class="font-medium">{$i18n.t('Status')}</dt>
			<dd aria-live="polite">
				{status === 'changed' ? $i18n.t('Changed') : $i18n.t(accessStatusLabels[status])}
			</dd>
		</dl>

		{#if canDecide && item.data.requested_role === 'editor'}
			<p class="mt-3">
				{$i18n.t(
					'Editors can inspect and change source code, preview changes and read logs. They cannot publish or manage permissions.'
				)}
			</p>
		{/if}
		{#if status === 'stale'}
			<p role="alert" class="mt-3">
				{$i18n.t('This request is no longer pending. Review any newer request in Notifications.')}
			</p>
		{/if}

		{#if canDecide}
			{#if error}
				<p role="alert" class="mt-3 text-red-700 dark:text-red-300">
					{#if error === 'viewer_limit'}
						{$i18n.t('The viewer list is full. Review the app allowlist before approving.')}
					{:else if error === 'editor_limit'}
						{$i18n.t('The editor list is full. Remove an editor before approving.')}
					{:else}
						{$i18n.t('Could not save the app access decision. Try again.')}
					{/if}
				</p>
			{/if}
			<div class="mt-4 flex flex-wrap items-center justify-end gap-2">
				<div role="status" class="me-auto">{busy ? $i18n.t('Saving...') : ''}</div>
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
