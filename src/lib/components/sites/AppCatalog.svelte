<script lang="ts">
	import { getContext, onMount, tick } from 'svelte';
	import { WEBUI_NAME, mobile, showSidebar } from '$lib/stores';
	import Icon from '$lib/components/chat/FileNav/Icon.svelte';
	import Badge from '$lib/components/common/Badge.svelte';
	import Modal from '$lib/components/common/Modal.svelte';
	import PageTitle from '$lib/components/common/PageTitle.svelte';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import Tooltip from '$lib/components/common/Tooltip.svelte';
	import SidebarIcon from '$lib/components/icons/Sidebar.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';
	import {
		CatalogRequestError,
		catalogDetails,
		catalogGrants,
		listCatalog,
		openCatalogApp,
		requestCatalogAccess,
		searchCatalog,
		setCatalogVisibility,
		sortCatalog,
		type CatalogDetails,
		type CatalogEntry,
		type CatalogGrant,
		type CatalogScope,
		type RequestedRole
	} from '$lib/apis/sites';
	import AppMembers from './AppMembers.svelte';
	import AppMenu from './AppMenu.svelte';

	type DialogOrigin = { item: CatalogEntry; trigger: HTMLElement | null };
	type RequestPrompt = DialogOrigin & {
		kind: 'restricted' | 'upgrade';
		pendingRole: RequestedRole | null;
	};

	const i18n = getContext<typeof import('$lib/i18n').default>('i18n');
	const buttonClass =
		'min-h-11 rounded-xl px-3 py-2 text-sm font-medium transition focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-sky-500 aria-disabled:opacity-60';
	const secondaryClass = 'bg-base-100 hover:bg-base-200 dark:bg-base-850 dark:hover:bg-base-800';
	const pillClass =
		'focus-ring inline-flex min-h-6.5 shrink-0 items-center justify-center rounded-full border border-base-100 bg-base-50/60 text-[0.8125rem] text-base-500 transition-colors hover:bg-base-100 hover:text-base-900 aria-disabled:opacity-60 dark:border-base-850 dark:bg-base-850/50 dark:text-base-400 dark:hover:bg-base-850 dark:hover:text-base-0';
	const rowClass =
		'flex min-h-12 min-w-0 items-center gap-2 rounded-lg px-2 py-1.5 text-[0.8125rem] leading-5 text-base-800 hover:bg-base-1000/[0.03] dark:text-base-200 dark:hover:bg-base-0/[0.03]';
	const linkClass =
		'focus-ring block w-fit max-w-full truncate rounded-sm text-base-600 underline hover:text-base-900 aria-disabled:opacity-60 dark:text-base-400 dark:hover:text-base-100';

	let scope: CatalogScope = 'all';
	let catalogs: Partial<Record<CatalogScope, { items: CatalogEntry[] | null; error?: true }>> = {};
	let query = '';
	let searchInput: HTMLInputElement;
	let listRequest: AbortController | null = null;
	let action: { controller: AbortController; readOnly: boolean } | null = null;
	let notice: 'unavailable' | 'open' | 'visibility' | (DialogOrigin & { upgrade: boolean }) | null =
		null;
	let dialog:
		| RequestPrompt
		| (DialogOrigin & { kind: 'details'; data: CatalogDetails })
		| (DialogOrigin & { kind: 'members' })
		| null = null;
	let selectedRole: RequestedRole = 'viewer';
	let requestError = false;
	let dialogClose: HTMLButtonElement;

	const rows = new Map<Element, string>();
	const queued = new Set<string>();
	// A null entry means this refresh checked the ID and found no grant.
	let grants = new Map<string, CatalogGrant | null>();
	let observer: IntersectionObserver | null = null;
	let grantRequest: AbortController | null = null;
	let grantBatch: Set<string> | null = null;
	let grantsError = false;

	$: listing = catalogs[scope];
	$: ordered = sortCatalog(listing?.items ?? [], $i18n.language);
	$: matches = searchCatalog(ordered, query, $i18n.language);
	$: roleLabels = { owner: $i18n.t('Owner'), editor: $i18n.t('Editor'), viewer: $i18n.t('Viewer') };
	$: editorDescription = $i18n.t(
		'Editors can inspect and change source code, preview changes and read logs. They cannot publish or manage permissions.'
	);
	$: canRequest =
		dialog?.kind === 'restricted'
			? selectedRole !== dialog.pendingRole
			: dialog?.kind === 'upgrade' && !dialog.pendingRole;

	const titleId = (id: string) => `listing-${id}`;

	const dismissDialog = () => {
		if (!dialog) return;
		const { item, trigger } = dialog;
		if (dialog.kind === 'details' && notice === 'open') notice = null;
		dialog = null;
		void tick().then(() => {
			if (!dialog && searchInput?.isConnected) {
				const target = trigger?.isConnected
					? trigger
					: (trigger?.id && document.getElementById(trigger.id)) ||
						document.getElementById(titleId(item.id));
				(target ?? searchInput).focus();
			}
		});
	};

	const closeDialog = () => {
		if (!action) dismissDialog();
	};

	const rememberGrant = (id: string, grant: CatalogGrant | null) => {
		// Older batch results must not replace a fresh, explicit access check.
		grantBatch?.delete(id);
		queued.delete(id);
		grants.set(id, grant);
		grants = grants;
	};

	const queueGrant = (id: string) => {
		if (!grantsError && !grants.has(id) && !grantBatch?.has(id)) queued.add(id);
	};

	const drainGrants = async () => {
		if (listRequest || grantRequest || grantsError || !queued.size) return;
		const controller = (grantRequest = new AbortController());
		try {
			// Collect rows mounted in the same render, including without an observer.
			await tick();
			while (!controller.signal.aborted && queued.size) {
				const ids: string[] = [];
				for (const id of queued) {
					queued.delete(id);
					ids.push(id);
					if (ids.length === 25) break;
				}
				const pending = (grantBatch = new Set(ids));
				const items = await catalogGrants(ids, controller.signal);
				if (controller.signal.aborted) return;
				for (const grant of items) {
					if (pending.delete(grant.id)) grants.set(grant.id, grant);
				}
				for (const id of pending) {
					grants.set(id, null);
					if (dialog?.kind === 'details' && dialog.item.id === id) dismissDialog();
				}
				grants = grants;
			}
		} catch {
			if (!controller.signal.aborted) {
				grants.clear();
				grants = grants;
				grantsError = true;
				if (dialog?.kind === 'details') dismissDialog();
			}
		} finally {
			if (grantRequest === controller) {
				grantRequest = null;
				grantBatch = null;
			}
		}
	};

	const observe = (node: Element, id: string) => {
		if (observer) observer.observe(node);
		else queueGrant(id);
	};

	const observeRow = (node: HTMLElement, id: string) => {
		rows.set(node, id);
		if (!listRequest) {
			observe(node, id);
			void drainGrants();
		}
		return {
			destroy() {
				observer?.unobserve(node);
				rows.delete(node);
				queued.delete(id);
				if (dialog?.item.id === id) dismissDialog();
				if (typeof notice === 'object' && notice?.item.id === id) notice = null;
			}
		};
	};

	const observeRows = () => {
		for (const [node, id] of rows) observe(node, id);
		void drainGrants();
	};

	const resetGrants = () => {
		observer?.disconnect();
		observer?.takeRecords();
		grantRequest?.abort();
		grantRequest = null;
		grantBatch = null;
		queued.clear();
		grants.clear();
		grants = grants;
		grantsError = false;
	};

	const retryGrants = () => {
		if (action || listRequest) return;
		resetGrants();
		observeRows();
	};

	const recheckGrant = (id: string) => {
		if (grantsError) {
			resetGrants();
			if (!listRequest) observeRows();
		}
		grantBatch?.delete(id);
		queued.add(id);
		void drainGrants();
	};

	const refresh = async (scopes: CatalogScope[] = [scope]) => {
		listRequest?.abort();
		const controller = (listRequest = new AbortController());
		if (dialog?.kind === 'details') dismissDialog();
		resetGrants();
		await Promise.all(
			scopes.map(async (target) => {
				if (catalogs[target]?.error) catalogs[target] = undefined;
				try {
					const items = await listCatalog(target, controller.signal);
					if (!controller.signal.aborted) catalogs[target] = { items };
				} catch {
					if (!controller.signal.aborted) catalogs[target] = { items: null, error: true };
				}
			})
		);
		await tick();
		if (controller.signal.aborted) return;
		listRequest = null;
		observeRows();
	};

	const refreshOnReturn = () => {
		if (action?.readOnly) {
			action.controller.abort();
			action = null;
		}
		if (!action && dialog?.kind !== 'members') dismissDialog();
		notice = null;
		void refresh();
	};

	const refreshFromControl = () => {
		if (action || listRequest) return;
		dismissDialog();
		notice = null;
		void refresh();
	};

	const switchScope = () => {
		if (action) return;
		dismissDialog();
		scope = scope === 'all' ? 'owned' : 'all';
		query = '';
		notice = null;
		void refresh();
	};

	const beginAction = (readOnly: boolean) => {
		const controller = new AbortController();
		action = { controller, readOnly };
		notice = null;
		return controller;
	};

	const endAction = (controller: AbortController) => {
		if (action?.controller === controller) action = null;
	};

	const unavailable = () => {
		dismissDialog();
		notice = 'unavailable';
		void refresh();
	};

	const access = async (
		item: CatalogEntry,
		trigger: HTMLElement | null,
		request?: RequestPrompt
	) => {
		if (action) return;
		const controller = beginAction(!request);
		const origin = dialog?.item.id === item.id ? dialog.trigger : trigger;
		const fromDetails = dialog?.kind === 'details';
		requestError = false;
		try {
			const result = await (request
				? requestCatalogAccess(item.id, selectedRole, controller.signal)
				: openCatalogApp(item.id, controller.signal));
			if (controller.signal.aborted) return;
			if (request) recheckGrant(item.id);
			if (result.status === 'allowed') {
				if (request?.kind === 'upgrade') {
					dismissDialog();
				} else {
					// Use the launch URL only for navigation, never for a rendered link.
					window.location.assign(result.url);
				}
				return;
			}
			if (!request) rememberGrant(item.id, null);
			if (!document.getElementById(titleId(item.id))) return;
			if (!dialog) origin?.focus();
			dialog = {
				item,
				trigger: origin,
				kind: request?.kind ?? 'restricted',
				pendingRole: result.status === 'pending' ? result.pending_role : null
			};
			selectedRole = dialog.kind === 'upgrade' ? 'editor' : dialog.pendingRole ?? 'viewer';
			if (request || fromDetails) {
				await tick();
				if (!controller.signal.aborted) dialogClose?.focus();
			}
		} catch (error) {
			if (controller.signal.aborted) return;
			if (error instanceof CatalogRequestError && error.status === 404) unavailable();
			else if (request) requestError = true;
			else notice = 'open';
		} finally {
			endAction(controller);
		}
	};

	const followLink = (
		event: MouseEvent & { currentTarget: HTMLAnchorElement },
		item: CatalogEntry
	) => {
		if (
			event.defaultPrevented ||
			event.button !== 0 ||
			event.metaKey ||
			event.ctrlKey ||
			event.shiftKey ||
			event.altKey
		)
			return;
		event.preventDefault();
		void access(item, event.currentTarget);
	};

	const submitRequest = () => {
		if (canRequest && (dialog?.kind === 'restricted' || dialog?.kind === 'upgrade')) {
			void access(dialog.item, dialog.trigger, dialog);
		}
	};

	const showMembers = (item: CatalogEntry, trigger: HTMLButtonElement) => {
		if (action || grants.get(item.id)?.role !== 'owner') return;
		notice = null;
		dialog = { kind: 'members', item, trigger };
	};

	const showDetails = async (
		item: CatalogEntry,
		upgrade: boolean,
		trigger = document.activeElement as HTMLElement | null
	) => {
		if (action) return;
		trigger?.focus();
		const controller = beginAction(true);
		try {
			const data = await catalogDetails(item.id, controller.signal);
			if (controller.signal.aborted || !document.getElementById(titleId(item.id))) return;
			rememberGrant(item.id, { id: item.id, role: data.role, url: data.url });
			trigger?.focus();
			if (upgrade && data.role === 'viewer') {
				requestError = false;
				selectedRole = 'editor';
				dialog = { item, trigger, kind: 'upgrade', pendingRole: data.pending_role };
			} else {
				dialog = { item, trigger, kind: 'details', data };
			}
		} catch (error) {
			if (controller.signal.aborted) return;
			if (error instanceof CatalogRequestError && error.status === 404) unavailable();
			else notice = { item, upgrade, trigger };
		} finally {
			endAction(controller);
		}
	};

	const changeVisibility = async (item: CatalogEntry, trigger: HTMLButtonElement) => {
		if (action) return;
		const controller = beginAction(false);
		try {
			await setCatalogVisibility(item.id, !item.hidden, controller.signal);
			if (controller.signal.aborted) return;
			if (document.activeElement === trigger) document.getElementById(titleId(item.id))?.focus();
			await refresh(['owned', 'all']);
		} catch {
			if (!controller.signal.aborted) notice = 'visibility';
		} finally {
			endAction(controller);
		}
	};

	onMount(() => {
		if (typeof IntersectionObserver !== 'undefined') {
			observer = new IntersectionObserver((entries) => {
				for (const { target, isIntersecting } of entries) {
					const id = rows.get(target);
					if (isIntersecting && id) queueGrant(id);
				}
				void drainGrants();
			});
		}
		void refresh();
		return () => {
			observer?.disconnect();
			observer?.takeRecords();
			queued.clear();
			listRequest?.abort();
			grantRequest?.abort();
			action?.controller.abort();
		};
	});
</script>

<PageTitle title={$i18n.t('App Catalog') + ' / ' + $WEBUI_NAME} />

<svelte:window
	on:focus={(event) => event.target === window && refreshOnReturn()}
	on:pageshow={(event) => event.persisted && refreshOnReturn()}
/>

<div
	class="flex h-full min-w-0 w-full flex-col {$showSidebar && !$mobile
		? 'md:max-w-[calc(100%-var(--sidebar-width))]'
		: ''}"
>
	<header class="flex shrink-0 items-center gap-0.5 px-1.5 pb-0.5 select-none md:gap-1 md:px-2.5">
		{#if $mobile}
			<Tooltip content={$showSidebar ? $i18n.t('Close Sidebar') : $i18n.t('Open Sidebar')}>
				<button
					id="sidebar-toggle-button"
					class="focus-ring flex shrink-0 cursor-pointer rounded-lg p-1.5 transition hover:bg-base-100 dark:hover:bg-base-850"
					aria-label={$showSidebar ? $i18n.t('Close Sidebar') : $i18n.t('Open Sidebar')}
					aria-expanded={$showSidebar}
					type="button"
					on:click={() => showSidebar.set(!$showSidebar)}
				>
					<SidebarIcon className="size-4" />
				</button>
			</Tooltip>
		{/if}
		<h1 class="px-1 py-1 text-sm font-normal text-base-900 dark:text-base-100">
			{$i18n.t('App Catalog')}
		</h1>
	</header>

	<div class="min-h-0 min-w-0 flex-1 overflow-x-hidden overflow-y-auto overscroll-contain px-3 pb-1">
		<div class="flex min-h-8 w-full flex-wrap items-center gap-x-2 gap-y-1 pb-1">
			<div class="flex min-w-32 flex-1 items-center gap-2 px-1 text-base-400 dark:text-base-500">
				<Icon name="search" size={14} />
				<input
					id="app-catalog-search"
					type="search"
					class="focus-ring min-w-0 flex-1 rounded bg-transparent text-[0.8125rem] text-base-800 outline-hidden placeholder:text-base-400 dark:text-base-100 dark:placeholder:text-base-500 [&::-webkit-search-cancel-button]:appearance-none"
					aria-label={$i18n.t('Search apps')}
					placeholder={$i18n.t('Search apps')}
					bind:this={searchInput}
					bind:value={query}
				/>
				{#if query}
					<button
						type="button"
						class="focus-ring flex size-6 shrink-0 items-center justify-center rounded-full hover:text-base-700 dark:hover:text-base-200"
						aria-label={$i18n.t('Clear search')}
						on:mousedown|preventDefault
						on:click={() => {
							query = '';
							searchInput.focus();
						}}
					>
						<XMark className="size-3" strokeWidth="2" />
					</button>
				{/if}
			</div>

			<div class="ms-auto flex shrink-0 items-center gap-1">
				<button
					type="button"
					class="{pillClass} px-2"
					aria-disabled={!!action}
					on:click={switchScope}
					>{scope === 'all' ? $i18n.t('Manage my listings') : $i18n.t('Back')}</button
				>
				<button
					type="button"
					class="{pillClass} size-6.5"
					aria-label={$i18n.t('Refresh')}
					title={$i18n.t('Refresh')}
					aria-disabled={!!action || !!listRequest}
					on:click={refreshFromControl}
				>
					<Icon name="refresh" size={14} />
				</button>
			</div>
		</div>

		{#if scope === 'owned'}
			<div class="px-2 pt-2 pb-1.5">
				<h2 class="text-sm text-base-900 dark:text-base-100">{$i18n.t('Manage my listings')}</h2>
				<p class="mt-0.5 text-xs leading-5 text-base-600 dark:text-base-400">
					{$i18n.t('Hiding an app removes its title from the catalog. It does not revoke access.')}
				</p>
			</div>
		{/if}

		{#if notice && !(notice === 'open' && dialog?.kind === 'details')}
			<div class="flex flex-wrap items-center gap-2 px-2 py-2 text-sm">
				<p role="alert" class="text-red-700 dark:text-red-300">
					{#if notice === 'unavailable'}
						{$i18n.t('App unavailable')}
					{:else if notice === 'open'}
						{$i18n.t('Could not open the app. Try again.')}
					{:else if notice === 'visibility'}
						{$i18n.t('Could not update the listing. Try again.')}
					{:else}
						{$i18n.t('Could not load app details.')}
					{/if}
				</p>
				{#if typeof notice === 'object'}
					{@const retry = notice}
					<button
						type="button"
						class="{pillClass} px-2"
						aria-disabled={!!action}
						on:click={() => showDetails(retry.item, retry.upgrade, retry.trigger)}
						>{$i18n.t('Retry')}</button
					>
				{/if}
			</div>
		{/if}
		{#if grantsError}
			<div class="flex flex-wrap items-center gap-2 px-2 py-2 text-sm">
				<p role="alert" class="text-red-700 dark:text-red-300">
					{$i18n.t('Could not load app access information.')}
				</p>
				<button
					type="button"
					class="{pillClass} px-2"
					aria-disabled={!!action || !!listRequest}
					on:click={retryGrants}>{$i18n.t('Retry')}</button
				>
			</div>
		{/if}

		{#if listing?.error}
			<div class="flex flex-col items-center gap-2 py-16 pb-24 text-center text-sm">
				<p role="alert">{$i18n.t('App Catalog unavailable')}</p>
				<button
					type="button"
					class="{pillClass} px-2"
					aria-disabled={!!action || !!listRequest}
					on:click={refreshFromControl}>{$i18n.t('Retry')}</button
				>
			</div>
		{:else if !listing?.items}
			<div role="status" class="flex w-full justify-center py-10">
				<Spinner className="size-4" />
				<span class="sr-only">{$i18n.t('Loading...')}</span>
			</div>
		{:else if !matches.length}
			<p role="status" class="py-16 pb-24 text-center text-sm text-base-900 dark:text-base-100">
				{#if listing.items.length}
					{$i18n.t('No apps match your search.')}
				{:else}
					{scope === 'owned' ? $i18n.t('You have no published apps.') : $i18n.t('No apps are listed.')}
				{/if}
			</p>
		{:else}
			<ul class="grid gap-y-0.5">
				{#each matches as item (item.id)}
					{@const grant = grants.get(item.id)}
					<li class={rowClass} use:observeRow={item.id}>
						<div class="min-w-0 flex-1">
							<div class="flex items-center gap-2">
								<button
									id={titleId(item.id)}
									type="button"
									class="focus-ring min-w-0 rounded-sm text-start wrap-anywhere hover:underline focus-visible:underline aria-disabled:opacity-60 {grant
										? ''
										: 'min-h-9 w-full'}"
									aria-disabled={!!action}
									on:click={(event) => access(item, event.currentTarget)}
									><bdi>{item.title}</bdi></button
								>
								{#if grant}
									<Badge type="subtle" content={roleLabels[grant.role]} />
								{/if}
							</div>
							{#if grant}
								<a
									class="{linkClass} text-xs"
									href={grant.url}
									dir="ltr"
									referrerpolicy="no-referrer"
									aria-disabled={!!action}
									on:click={(event) => followLink(event, item)}>{grant.url}</a
								>
							{/if}
						</div>
						{#if grant}
							<AppMenu
								title={item.title}
								role={grant.role}
								triggerId={`listing-menu-${item.id}`}
								onDetails={() => showDetails(item, false)}
								onUpgrade={() => showDetails(item, true)}
								onManage={(trigger) => showMembers(item, trigger)}
							/>
						{/if}
						{#if scope === 'owned' && grant?.role === 'owner'}
							<button
								type="button"
								class="{pillClass} px-2"
								aria-disabled={!!action}
								aria-describedby={titleId(item.id)}
								on:click={(event) => changeVisibility(item, event.currentTarget)}
								>{item.hidden ? $i18n.t('Show') : $i18n.t('Hide')}</button
							>
						{/if}
					</li>
				{/each}
			</ul>
		{/if}
	</div>
</div>

{#if dialog?.kind === 'members'}
	<AppMembers item={dialog.item} onClose={dismissDialog} onUnavailable={unavailable} />
{:else if dialog}
	{@const current = dialog}
	<Modal
		size="sm"
		ariaLabel={current.kind === 'details' ? $i18n.t('App details') : current.item.title}
		onRequestClose={closeDialog}
	>
		<div class="max-h-[calc(100dvh-2rem)] overflow-y-auto p-5 text-sm text-base-800 dark:text-base-200">
			{#if current.kind === 'details'}
				<h2 class="text-base font-semibold">{$i18n.t('App details')}</h2>
				<dl class="mt-3 grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
					<dt class="font-medium">{$i18n.t('App')}</dt>
					<dd class="wrap-anywhere"><bdi>{current.item.title}</bdi></dd>
					<dt class="font-medium">{$i18n.t('App URL')}</dt>
					<dd class="min-w-0">
						<a
							class={linkClass}
							href={current.data.url}
							dir="ltr"
							referrerpolicy="no-referrer"
							aria-disabled={!!action}
							on:click={(event) => followLink(event, current.item)}>{current.data.url}</a
						>
					</dd>
					<dt class="font-medium">{$i18n.t('Current role')}</dt>
					<dd>{roleLabels[current.data.role]}</dd>
					<dt class="font-medium">{$i18n.t('Owner')}</dt>
					<dd class="wrap-anywhere"><bdi>{current.data.owner}</bdi></dd>
					{#if current.data.pending_role}
						<dt class="font-medium">{$i18n.t('Pending request')}</dt>
						<dd>{roleLabels[current.data.pending_role]}</dd>
					{/if}
				</dl>
				{#if notice === 'open'}
					<p role="alert" class="mt-2 text-red-700 dark:text-red-300">
						{$i18n.t('Could not open the app. Try again.')}
					</p>
				{/if}
			{:else}
				<h2 class="wrap-anywhere text-base font-semibold"><bdi>{current.item.title}</bdi></h2>
				<p role="status" class:mt-2={!!current.pendingRole || current.kind === 'restricted'}>
					{#if current.pendingRole}
						{$i18n.t('Request pending: {{role}}', { role: roleLabels[current.pendingRole] })}
					{:else if current.kind === 'restricted'}
						{$i18n.t('This app is restricted')}
					{/if}
				</p>
				{#if current.kind === 'restricted'}
					{#if current.pendingRole}
						<p class="mt-2">{$i18n.t('Changing the role replaces your pending request.')}</p>
					{/if}
					<fieldset class="mt-3 disabled:opacity-60" disabled={!!action}>
						<legend class="font-medium">{$i18n.t('Requested role')}</legend>
						<label class="mt-2 flex items-start gap-2">
							<input
								class="focus-ring mt-1 shrink-0"
								type="radio"
								name="catalog-role"
								value="viewer"
								aria-labelledby="catalog-viewer-role"
								aria-describedby="catalog-viewer-description"
								bind:group={selectedRole}
							/>
							<span>
								<span id="catalog-viewer-role" class="block font-medium">{roleLabels.viewer}</span>
								<span id="catalog-viewer-description">{$i18n.t('Viewers can open the published app.')}</span>
							</span>
						</label>
						<label class="mt-2 flex items-start gap-2">
							<input
								class="focus-ring mt-1 shrink-0"
								type="radio"
								name="catalog-role"
								value="editor"
								aria-labelledby="catalog-editor-role"
								aria-describedby="catalog-editor-description"
								bind:group={selectedRole}
							/>
							<span>
								<span id="catalog-editor-role" class="block font-medium">{roleLabels.editor}</span>
								<span id="catalog-editor-description">{editorDescription}</span>
							</span>
						</label>
					</fieldset>
				{:else if !current.pendingRole}
					<p class="mt-3 font-medium">{roleLabels.editor}</p>
					<p>{editorDescription}</p>
				{/if}
				{#if requestError}
					<p role="alert" class="mt-2 text-red-700 dark:text-red-300">
						{$i18n.t('Could not request access. Try again.')}
					</p>
				{/if}
			{/if}
			<div class="mt-4 flex flex-wrap justify-end gap-2">
				<button
					bind:this={dialogClose}
					type="button"
					class="{buttonClass} {secondaryClass}"
					aria-disabled={!!action}
					on:click={closeDialog}
				>
					{current.kind === 'details' || current.pendingRole ? $i18n.t('Close') : $i18n.t('Cancel')}
				</button>
				{#if current.kind === 'restricted' || (current.kind === 'upgrade' && !current.pendingRole)}
					<button
						type="button"
						class="{buttonClass} bg-base-900 text-base-0 hover:bg-base-1000 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
						aria-disabled={!!action || !canRequest}
						aria-busy={!!action}
						on:click={submitRequest}
					>
						{#if current.pendingRole}
							{$i18n.t('Change request')}
						{:else if current.kind === 'upgrade'}
							{$i18n.t('Request editor access')}
						{:else}
							{$i18n.t('Request access')}
						{/if}
					</button>
				{/if}
			</div>
		</div>
	</Modal>
{/if}
