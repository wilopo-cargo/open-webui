<script lang="ts">
	import { getContext, onMount } from 'svelte';
	import type { Writable } from 'svelte/store';
	import type { i18n as i18nType } from 'i18next';
	import { getWiloSources, setWiloSources, type WiloSourcesConfig } from '$lib/apis/configs';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';

	export let formId = '';

	const i18n: Writable<i18nType> = getContext('i18n');

	let config: WiloSourcesConfig | null = null;
	let saved: Record<string, string> = {};
	let status: 'busy' | 'ready' | 'load-error' | 'save-error' | 'saved' = 'busy';

	const settings = (from: WiloSourcesConfig) =>
		from.sources.map(({ source, mode, testers, connections }) => [source, { mode, testers, connections }] as const);
	const show = (latest: WiloSourcesConfig) => {
		config = latest;
		saved = Object.fromEntries(settings(latest).map(([source, setting]) => [source, JSON.stringify(setting)]));
	};

	const load = async () => {
		status = 'busy';
		try {
			show(await getWiloSources(localStorage.token));
			status = 'ready';
		} catch {
			status = 'load-error';
		}
	};

	const save = async () => {
		if (!config) return;
		status = 'busy';
		try {
			// Only what changed here. Another admin may have switched a source off meanwhile.
			const changed = settings(config).filter(([source, setting]) => JSON.stringify(setting) !== saved[source]);
			show(await setWiloSources(localStorage.token, Object.fromEntries(changed)));
			status = 'saved';
		} catch {
			status = 'save-error';
		}
	};

	onMount(load);
</script>

<div class="my-4 space-y-2 px-1" data-testid="wilo-sources">
	<div class="text-xs font-medium text-base-900 dark:text-base-100">{$i18n.t('More work from V3')}</div>
	<p class="text-xs text-base-600 dark:text-base-400">
		{$i18n.t(
			'Wilo adds these to the list and the morning brief of the person V3 assigns them to. Start each one with Test: only the testers you choose see it, and they mark every row as right or wrong. Switch it on when at least 18 of 20 are right, and off again when more than 10% are marked wrong. Keep the one about quiet customers off around Chinese New Year and Lebaran, when factories are closed. The first two are urgent: Wilo also posts those during working hours, at most three times a day, and can notify the devices where people switch that on. Works only when V3 requests are on.'
		)}
	</p>
	{#if status === 'load-error'}
		<p class="text-xs text-red-600 dark:text-red-400" role="alert">{$i18n.t('Could not load this setting.')}</p>
		<button
			type="button"
			class="rounded-md px-2 py-1 text-xs text-base-600 hover:text-base-900 dark:text-base-400 dark:hover:text-base-100"
			on:click={load}
		>
			{$i18n.t('Retry')}
		</button>
	{:else if config}
		<ul class="space-y-2">
			{#each config.sources as source (source.source)}
				<li class="space-y-1">
					<label for={`${formId}-${source.source}`} class="block text-xs text-base-900 dark:text-base-100">{source.title}</label>
					<SettingsSelect
						id={`${formId}-${source.source}`}
						aria-describedby={`${formId}-${source.source}-counts`}
						bind:value={source.mode}
						disabled={status === 'busy'}
						on:change={() => (status = 'ready')}
					>
						<option value="off">{$i18n.t('Off')}</option>
						<option value="shadow">{$i18n.t('Test')}</option>
						<option value="on">{$i18n.t('On')}</option>
					</SettingsSelect>
					<p id={`${formId}-${source.source}-counts`} class="text-xs text-base-600 dark:text-base-400">
						{$i18n.t('Last 30 days: {{seen}} mentioned or marked, {{right}} right, {{wrong}} wrong', source)}{source.seen
							? ` (${Math.round((100 * source.wrong) / source.seen)}%)`
							: ''}
					</p>
					{#if source.reasons.length}
						<ul class="list-disc pl-4 text-xs text-base-600 dark:text-base-400">
							{#each source.reasons as reason, index (index)}<li class="break-words">{reason}</li>{/each}
						</ul>
					{/if}
					{#if source.source === 'wa_waiting' && source.mode !== 'off'}
						<fieldset class="space-y-1 px-2 text-xs text-base-600 dark:text-base-400">
							<legend>{$i18n.t('Connections to read WhatsApp through')}</legend>
							{#each config.connections as connection (connection.id)}
								<label class="flex w-fit items-center gap-2">
									<input
										type="checkbox"
										class="accent-blue-500"
										value={connection.id}
										disabled={status === 'busy'}
										bind:group={source.connections}
										on:change={() => (status = 'ready')}
									/>
									{connection.name}
									{#if source.connections.includes(connection.id)}
										<span>
											{connection.read_at
												? $i18n.t('read {{time}}, {{waiting}} waiting', {
														time: new Date(connection.read_at * 1000).toLocaleString($i18n.language, {
															dateStyle: 'short',
															timeStyle: 'short'
														}),
														waiting: connection.waiting
													})
												: $i18n.t('not read yet')}
										</span>
									{/if}
								</label>
								{#if connection.unmarked.length && source.connections.includes(connection.id)}
									<div class="break-words pl-6">
										{$i18n.t('Skipped, no marking in the group name: {{names}}', { names: connection.unmarked.join(', ') })}
									</div>
								{/if}
							{:else}
								<div>{$i18n.t('No MCP connection with a shared key yet.')}</div>
							{/each}
							<div>
								{$i18n.t(
									"Wilo reads these every ten minutes and saves only who waits and since when. People see their own customers, not the chats. A group needs the customer's marking in its name."
								)}
							</div>
						</fieldset>
					{/if}
					{#if source.mode === 'shadow'}
						<details class="text-xs text-base-600 dark:text-base-400" open>
							<summary class="cursor-pointer">
								{$i18n.t('Testers ({{count}})', {
									count: config.people.filter(({ id }) => source.testers.includes(id)).length
								})}
							</summary>
							<div class="mt-1 max-h-40 space-y-1 overflow-y-auto px-2">
								{#each config.people as person (person.id)}
									<label class="flex w-fit items-center gap-2">
										<input
											type="checkbox"
											class="accent-blue-500"
											value={person.id}
											disabled={status === 'busy'}
											bind:group={source.testers}
											on:change={() => (status = 'ready')}
										/>
										{person.name}
									</label>
								{:else}
									{$i18n.t('Nobody has started Wilo yet.')}
								{/each}
							</div>
						</details>
					{/if}
				</li>
			{/each}
		</ul>
		<div class="flex flex-wrap items-center gap-2">
			<button
				type="button"
				class="flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-base-900 px-2.5 text-xs text-base-0 transition hover:bg-base-1000 disabled:opacity-60 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
				disabled={status === 'busy'}
				on:click={save}
			>
				{$i18n.t('Save sources')}
			</button>
			<p
				class="text-xs {status === 'save-error' ? 'text-red-600 dark:text-red-400' : 'text-base-600 dark:text-base-400'}"
				role="status"
			>
				{status === 'saved'
					? $i18n.t('Saved.')
					: status === 'save-error'
						? $i18n.t('Could not save this setting. Try again.')
						: ''}
			</p>
		</div>
	{/if}
</div>
