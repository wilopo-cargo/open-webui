<script lang="ts">
	import { getContext, onMount, tick } from 'svelte';
	import {
		CatalogRequestError,
		catalogMembers,
		changeCatalogMember,
		type CatalogEntry,
		type CatalogMember,
		type CatalogMembers,
		type RequestedRole
	} from '$lib/apis/sites';
	import Icon from '$lib/components/chat/FileNav/Icon.svelte';
	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import GlobeAlt from '$lib/components/icons/GlobeAlt.svelte';
	import LockClosed from '$lib/components/icons/LockClosed.svelte';
	import User from '$lib/components/icons/User.svelte';
	import Modal from '$lib/components/common/Modal.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';

	export let item: CatalogEntry;
	export let onClose: () => void;
	export let onUnavailable: () => void;

	type ActiveMember = Extract<CatalogMember, { role: RequestedRole }>;
	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');
	const buttonClass =
		'focus-ring flex h-7 items-center justify-center rounded-lg px-2.5 text-xs font-normal transition aria-disabled:opacity-60';
	const secondaryClass =
		'bg-base-100 hover:bg-base-100/70 text-base-800 dark:bg-base-850 dark:hover:bg-base-850/60 dark:text-base-0';
	const iconClass =
		'focus-ring flex size-7 shrink-0 items-center justify-center rounded-lg text-base-500 transition hover:text-base-900 dark:text-base-400 dark:hover:text-base-100 aria-disabled:opacity-60';
	let access: CatalogMembers | null = null;
	let request: AbortController | null = null;
	let saving = false;
	let loadFailed = false;
	let changeError: string | null = null;
	let updated = false;
	let confirmation: { member: ActiveMember; trigger: HTMLButtonElement } | null = null;
	let query = '';
	let closeButton: HTMLButtonElement;
	let cancelButton: HTMLButtonElement;
	let errorMessage: HTMLParagraphElement;
	let searchInput: HTMLInputElement;

	$: search = query.trim().toLowerCase();
	$: roster = filterRoster(access, search);
	$: showOwner = access?.owner.includes(search);

	function filterRoster(data: CatalogMembers | null, search: string) {
		const active: ActiveMember[] = [];
		const revoked: string[] = [];
		let listed = search === data?.owner;
		for (const member of data?.members ?? []) {
			if (!member.email.includes(search)) continue;
			if (member.email === search) listed = true;
			if (member.role === 'revoked') revoked.push(member.email);
			else active.push(member);
		}
		const direct =
			data?.company_wide &&
			!listed &&
			/^[a-z0-9.!#$%&'+/=?^_`{|}~-]+@[^@]+$/.test(search) &&
			search.endsWith(data.owner.slice(data.owner.lastIndexOf('@')))
				? search
				: null;
		if (direct) active.push({ email: direct, role: 'viewer' });
		return { active, revoked, direct };
	}

	function focusList(trigger?: HTMLElement) {
		(trigger?.isConnected ? trigger : (searchInput ?? closeButton))?.focus();
	}

	function close() {
		if (saving) return;
		if (confirmation) {
			const { trigger } = confirmation;
			confirmation = null;
			changeError = null;
			void tick().then(() => focusList(trigger));
		} else {
			onClose();
		}
	}

	function unavailable(error: unknown) {
		if (
			error instanceof CatalogRequestError &&
			(error.status === 401 || error.status === 403 || error.status === 404)
		) {
			onUnavailable();
			return true;
		}
		return false;
	}

	async function load(controller: AbortController) {
		loadFailed = false;
		try {
			const result = await catalogMembers(item.id, controller.signal);
			if (controller.signal.aborted) return;
			result.members.sort((a, b) => a.email.localeCompare(b.email));
			access = result;
		} catch (error) {
			if (controller.signal.aborted) return;
			access = null;
			if (!unavailable(error)) loadFailed = true;
		}
	}

	async function refresh() {
		if (saving) return;
		request?.abort();
		const controller = (request = new AbortController());
		const active = document.activeElement;
		const trigger = confirmation?.trigger;
		confirmation = null;
		changeError = null;
		updated = false;
		await load(controller);
		if (controller.signal.aborted) return;
		request = null;
		await tick();
		if (!controller.signal.aborted && (trigger || (active && !active.isConnected))) {
			focusList(trigger);
		}
	}

	function confirmRevoke(member: ActiveMember, trigger: HTMLButtonElement) {
		if (request) return;
		changeError = null;
		updated = false;
		confirmation = { member, trigger };
		void tick().then(() => cancelButton?.focus());
	}

	async function change(member: ActiveMember, role: CatalogMember['role'], trigger: HTMLElement) {
		if (request) return;
		const controller = (request = new AbortController());
		saving = true;
		changeError = null;
		updated = false;
		try {
			try {
				await changeCatalogMember(item.id, member, role, controller.signal);
				if (controller.signal.aborted) return;
				updated = true;
			} catch (error) {
				if (controller.signal.aborted || unavailable(error)) return;
				const stale =
					error instanceof CatalogRequestError &&
					error.status === 409 &&
					error.detail === 'member_stale';
				changeError = error instanceof CatalogRequestError ? (error.detail ?? 'retry') : 'retry';
				if (!stale) {
					await tick();
					if (!controller.signal.aborted) errorMessage?.focus();
					return;
				}
			}
			await load(controller);
			if (controller.signal.aborted) return;
			confirmation = null;
			await tick();
			if (controller.signal.aborted) return;
			if (changeError) errorMessage?.focus();
			else focusList(trigger);
		} finally {
			saving = false;
			request = null;
		}
	}

	onMount(() => {
		void refresh();
		return () => request?.abort();
	});
</script>

<svelte:window
	on:focus={(event) => event.target === window && refresh()}
	on:pageshow={(event) => event.persisted && refresh()}
/>

<Modal
	size="sm"
	className="rounded-2xl bg-base-0 dark:bg-base-900"
	ariaLabel={confirmation ? $i18n.t('Revoke access') : $i18n.t('Manage access')}
	onRequestClose={close}
>
	<div class="max-h-[calc(100dvh-2rem)] overflow-y-auto px-4 pt-3 pb-3 text-sm dark:text-base-100">
		{#if confirmation}
			<h2 class="mt-1 mb-2.5 font-medium">{$i18n.t('Revoke access')}</h2>
		{:else}
			<header class="flex items-center justify-between gap-2 pb-2">
				<h2 class="min-w-0 truncate font-medium">
					{$i18n.t('Manage access')}: <bdi>{item.title}</bdi>
				</h2>
				<button
					bind:this={closeButton}
					type="button"
					class="{iconClass} -me-1.5"
					aria-label={$i18n.t('Close')}
					aria-disabled={saving}
					on:click={close}
				>
					<XMark className="size-4" />
				</button>
			</header>
		{/if}

		{#if request || updated}
			<p role="status" class={access ? 'sr-only' : 'py-3 text-center text-xs text-base-500'}>
				{saving ? $i18n.t('Saving...') : request ? $i18n.t('Loading...') : $i18n.t('Access updated')}
			</p>
		{/if}
		{#if changeError}
			<p bind:this={errorMessage} role="alert" tabindex="-1" class="mt-2 text-red-700 dark:text-red-300">
				{#if changeError === 'member_stale'}
					{$i18n.t("This member's access changed. Review the current role before trying again.")}
				{:else if changeError === 'viewer_limit'}
					{$i18n.t('The viewer list is full. Revoke a viewer before trying again.')}
				{:else if changeError === 'editor_limit'}
					{$i18n.t('The editor list is full. Change an editor to Viewer or revoke their access.')}
				{:else if changeError === 'exclusion_limit'}
					{$i18n.t('The exclusion list is full. You cannot revoke another member while this app is company-wide.')}
				{:else if changeError === 'invalid_request'}
					{$i18n.t('Enter a valid company email address.')}
				{:else}
					{$i18n.t('Could not update access. Try again.')}
				{/if}
			</p>
		{/if}
		{#if loadFailed}
			<div class="mt-2 flex flex-wrap items-center gap-2">
				<p role="alert" class="text-red-700 dark:text-red-300">{$i18n.t('Could not load members.')}</p>
				<button type="button" class="{buttonClass} {secondaryClass}" on:click={refresh}>
					{$i18n.t('Retry')}
				</button>
			</div>
		{/if}

		{#if access}
			<div hidden={!!confirmation} aria-busy={!!request}>
				<div class="-mx-1 rounded-xl bg-base-50/60 px-3 py-2 dark:bg-base-0/[0.03]">
					<div class="flex h-6 items-center gap-2 text-[0.8125rem] font-medium text-base-800 dark:text-base-200">
						{#if access.company_wide}
							<GlobeAlt className="size-3.5 text-base-500 dark:text-base-400" />
							{$i18n.t('Company-wide access')}
						{:else}
							<LockClosed className="size-3.5 text-base-500 dark:text-base-400" />
							{$i18n.t('Restricted')}
						{/if}
					</div>
					<p class="mt-0.5 text-xs leading-5 text-base-500 dark:text-base-400">
						{access.company_wide
							? $i18n.t('Eligible employees have Viewer access by default unless you revoke it.')
							: $i18n.t('Only the owner and listed members can open this app.')}
					</p>
				</div>

				<div class="my-2 flex items-center gap-2 text-base-500 dark:text-base-400">
					<Icon name="search" size={14} />
					<input
						type="search"
						class="focus-ring h-8 min-w-0 flex-1 rounded bg-transparent text-[0.8125rem] text-base-800 placeholder:text-base-400 dark:text-base-200"
						aria-label={$i18n.t('Search members')}
						placeholder={$i18n.t('Search members')}
						spellcheck="false"
						autocomplete="off"
						maxlength="254"
						bind:this={searchInput}
						bind:value={query}
					/>
					<Tooltip content={$i18n.t('Refresh')}>
						<button
							type="button"
							class={iconClass}
							aria-label={$i18n.t('Refresh')}
							aria-disabled={!!request}
							on:click={() => !request && refresh()}
						>
							<span class:animate-spin={!!request}><Icon name="refresh" size={14} /></span>
						</button>
					</Tooltip>
				</div>

				<h3 class="mb-1.5 text-xs text-base-500 dark:text-base-400">{$i18n.t('Members')}</h3>
				<ul class="flex flex-col gap-1">
					{#if showOwner}
						<li class="flex items-center gap-2 pb-1.5">
							<User className="size-5 shrink-0 text-base-500" />
							<bdi class="min-w-0 flex-1 truncate" title={access.owner}>{access.owner}</bdi>
							<span class="py-1 text-xs text-base-500 dark:text-base-400">{$i18n.t('Owner')}</span>
						</li>
					{/if}
					{#each roster.active as member, index (member.email)}
						{@const emailId = `catalog-member-${index}`}
						<li class="flex items-center justify-between gap-2 border-b border-base-50/50 pb-1.5 last:border-0 dark:border-base-850/50">
							<User className="size-5 shrink-0 text-base-500" />
							<div class="min-w-0 flex-1">
								<bdi id={emailId} class="block truncate" title={member.email}>{member.email}</bdi>
								{#if roster.direct === member.email}
									<p class="text-xs text-base-500">{$i18n.t('Not in the member list')}</p>
								{/if}
							</div>
							<div class="flex shrink-0 items-center gap-1.5">
								<select
									aria-label={$i18n.t('Access level')}
									aria-describedby={emailId}
									class="focus-ring rounded bg-transparent py-1 pe-5 text-sm disabled:opacity-60"
									value={member.role}
									disabled={!!request}
									on:change={(event) => {
										const select = event.currentTarget;
										const role = select.value as RequestedRole;
										select.value = member.role;
										if (role !== member.role) void change(member, role, select);
									}}
								>
									<option value="viewer">{$i18n.t('Viewer')}</option>
									<option value="editor">{$i18n.t('Editor')}</option>
								</select>
								<Tooltip content={$i18n.t('Revoke access')}>
									<button
										type="button"
										class={iconClass}
										aria-label={$i18n.t('Remove {{name}}', { name: member.email })}
										aria-disabled={!!request}
										on:click={(event) => confirmRevoke(member, event.currentTarget)}
									>
										<XMark className="size-4" />
									</button>
								</Tooltip>
							</div>
						</li>
					{/each}
				</ul>
				{#if !showOwner && !roster.active.length && !roster.revoked.length}
					<p role="status" class="py-3 text-center text-xs text-base-500">
						{$i18n.t('No members match your search.')}
						{#if access.company_wide}
							{$i18n.t('Enter a full company email to manage someone outside the list.')}
						{/if}
					</p>
				{/if}
				{#if roster.revoked.length}
					<h3 class="mt-3 text-xs text-base-500 dark:text-base-400">{$i18n.t('Revoked')}</h3>
					<ul class="mt-1">
						{#each roster.revoked as email (email)}
							<li class="py-1 wrap-anywhere"><bdi>{email}</bdi></li>
						{/each}
					</ul>
				{/if}
			</div>
		{/if}

		{#if confirmation}
			{@const target = confirmation}
			<p id="catalog-revoke-target" class="wrap-anywhere text-base-600 dark:text-base-300">
				{$i18n.t('Remove {{email}} from {{app}}?', { email: target.member.email, app: item.title })}
			</p>
			<p id="catalog-revoke-help" class="mt-2 text-xs leading-5 text-base-500 dark:text-base-400">
				{#if access?.company_wide}
					{$i18n.t('This also removes their company-wide Viewer access.')}
				{/if}
				{$i18n.t('If the member has an eligible account, they will receive a notification.')}
				{$i18n.t('They can request access again while the app is listed.')}
			</p>
			<div class="mt-5 mb-1 flex gap-1.5">
				<button
					bind:this={cancelButton}
					type="button"
					class="{buttonClass} {secondaryClass} w-full"
					aria-disabled={saving}
					aria-describedby="catalog-revoke-target"
					on:click={close}
				>
					{$i18n.t('Cancel')}
				</button>
				<button
					type="button"
					class="{buttonClass} w-full bg-base-900 text-base-0 hover:bg-base-1000 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
					aria-disabled={!!request}
					aria-describedby="catalog-revoke-target catalog-revoke-help"
					on:click={() => change(target.member, 'revoked', target.trigger)}
				>
					{saving ? $i18n.t('Saving...') : $i18n.t('Revoke access')}
				</button>
			</div>
		{/if}
	</div>
</Modal>
