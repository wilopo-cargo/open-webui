<script lang="ts">
	import { getContext, onMount } from 'svelte';
	import type { Writable } from 'svelte/store';
	import type { i18n as i18nType } from 'i18next';
	import { getWiloTargets, setWiloTargets, type WiloTargetsConfig } from '$lib/apis/configs';
	import { getAllTeams, type Team } from '$lib/apis/teams';
	import SettingsSelect from '$lib/components/common/SettingsSelect.svelte';
	import { config } from '$lib/stores';

	export let formId = '';

	const i18n: Writable<i18nType> = getContext('i18n');

	let teams: Team[] = [];
	let teamId = '';
	let holidays = '';
	let blockers = false;
	let tips = false;
	let questions = false;
	let rules = false;
	let alerts = false;
	let threads: WiloTargetsConfig['threads'] = 'off';
	let testers: string[] = [];
	let people: WiloTargetsConfig['people'] = [];
	let uncounted: string[] = [];
	let status: 'busy' | 'ready' | 'load-error' | 'date-error' | 'save-error' | 'saved' = 'busy';

	const show = (saved: WiloTargetsConfig) => {
		teamId = saved.team_id;
		holidays = saved.holidays.join('\n');
		blockers = saved.blockers;
		tips = saved.tips;
		questions = saved.questions;
		rules = saved.rules;
		alerts = saved.alerts;
		threads = saved.threads;
		testers = saved.thread_testers;
		people = saved.people;
		uncounted = saved.uncounted;
	};

	const load = async () => {
		status = 'busy';
		try {
			const all = $config?.features?.enable_teams ? await getAllTeams(localStorage.token) : [];
			teams = all.filter((team) => !team.parent_id && !team.archived_at);
			show(await getWiloTargets(localStorage.token));
			status = 'ready';
		} catch {
			status = 'load-error';
		}
	};

	const save = async () => {
		status = 'busy';
		try {
			const days = holidays.split(/\s+/).filter(Boolean);
			show(
				await setWiloTargets(localStorage.token, {
					team_id: teamId, holidays: days, blockers, tips, questions, rules, alerts, threads, thread_testers: testers
				})
			);
			status = 'saved';
		} catch (error) {
			status = error instanceof Error && error.cause === 422 ? 'date-error' : 'save-error';
		}
	};

	onMount(load);
</script>

<div class="my-4 space-y-2 px-1">
	<label
		for={`${formId}-wilo-team`}
		class="block text-xs font-medium text-base-900 dark:text-base-100"
	>
		{$i18n.t('Targets')}
	</label>
	<p id={`${formId}-wilo-team-description`} class="text-xs text-base-600 dark:text-base-400">
		{$i18n.t(
			"Choose the company's top team. Leaders can then set targets for their teams in Wilo's chat and see their people's V3 requests. Only admins can change who is in those teams."
		)}
	</p>
	{#if status === 'load-error'}
		<p class="text-xs text-red-600 dark:text-red-400" role="alert">
			{$i18n.t('Could not load this setting.')}
		</p>
		<button
			type="button"
			class="rounded-md px-2 py-1 text-xs text-base-600 hover:text-base-900 dark:text-base-400 dark:hover:text-base-100"
			on:click={load}
		>
			{$i18n.t('Retry')}
		</button>
	{:else}
		<SettingsSelect
			id={`${formId}-wilo-team`}
			aria-describedby={`${formId}-wilo-team-description`}
			bind:value={teamId}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value="">{$i18n.t('Off')}</option>
			{#each teams as team (team.id)}
				<option value={team.id}>{team.name}</option>
			{/each}
		</SettingsSelect>
		{#if !teams.length && status !== 'busy'}
			<p class="text-xs text-base-600 dark:text-base-400">
				{$i18n.t('No teams yet. Switch on Teams and create them first.')}
			</p>
		{/if}
		<label
			for={`${formId}-wilo-holidays`}
			class="block text-xs font-medium text-base-900 dark:text-base-100"
		>
			{$i18n.t('Days off')}
		</label>
		<p id={`${formId}-wilo-holidays-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t('One date per line, like 2027-01-31. Sundays are always off. Deadlines skip these days.')}
		</p>
		<textarea
			id={`${formId}-wilo-holidays`}
			aria-describedby={`${formId}-wilo-holidays-description`}
			class="block min-h-24 w-full resize-y overflow-y-auto rounded-lg bg-base-50 px-3 py-2 text-[0.8125rem] leading-5 text-base-900 focus-visible:ring-2 focus-visible:ring-base-500 dark:bg-base-850 dark:text-base-100"
			rows={4}
			autocomplete="off"
			disabled={status === 'busy'}
			bind:value={holidays}
			on:input={() => (status = 'ready')}
		></textarea>
		<label
			for={`${formId}-wilo-blockers`}
			class="block text-xs font-medium text-base-900 dark:text-base-100"
		>
			{$i18n.t('Blockers and Monday summary')}
		</label>
		<p id={`${formId}-wilo-blockers-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t(
				'People can share what keeps them from finishing a request. Their leader reads it first. After an answer, or one working day without one, the leaders above and all division heads can read it too. On Mondays, leaders get a summary of their teams. Works only when a team is chosen for targets.'
			)}
		</p>
		<SettingsSelect
			id={`${formId}-wilo-blockers`}
			aria-describedby={`${formId}-wilo-blockers-description`}
			bind:value={blockers}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value={false}>{$i18n.t('Off')}</option>
			<option value={true}>{$i18n.t('On')}</option>
		</SettingsSelect>
		<label for={`${formId}-wilo-tips`} class="block text-xs font-medium text-base-900 dark:text-base-100">
			{$i18n.t('Tips')}
		</label>
		<p id={`${formId}-wilo-tips-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t(
				"People can share how something is done or was solved with their division, and all division heads can read it. Wilo reads each person's own chats after 15 quiet minutes and keeps private drafts that only they can share. The AI's own memory then holds only how someone likes to work. Tell people before you switch this on. Works only when a team is chosen for targets."
			)}
		</p>
		<SettingsSelect
			id={`${formId}-wilo-tips`}
			aria-describedby={`${formId}-wilo-tips-description`}
			bind:value={tips}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value={false}>{$i18n.t('Off')}</option>
			<option value={true}>{$i18n.t('On')}</option>
		</SettingsSelect>
		<label for={`${formId}-wilo-questions`} class="block text-xs font-medium text-base-900 dark:text-base-100">
			{$i18n.t('Questions between colleagues')}
		</label>
		<p id={`${formId}-wilo-questions-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t(
				"In Wilo's chat, people can ask a colleague something. Only that colleague reads the question, and only the person who asked reads the answer. Both need to have started Wilo."
			)}
		</p>
		<SettingsSelect
			id={`${formId}-wilo-questions`}
			aria-describedby={`${formId}-wilo-questions-description`}
			bind:value={questions}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value={false}>{$i18n.t('Off')}</option>
			<option value={true}>{$i18n.t('On')}</option>
		</SettingsSelect>
		<label for={`${formId}-wilo-rules`} class="block text-xs font-medium text-base-900 dark:text-base-100">
			{$i18n.t('Actions without asking')}
		</label>
		<p id={`${formId}-wilo-rules-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t(
				"After someone approved the same kind of change in V3 at least three times, they can let Wilo do it without asking: closing a task, or logging a lead follow-up. It works only in their own chat with Wilo, at most 20 times a day and for at most 90 days. Their next brief says what Wilo did. Switching this off stops it for everyone at once."
			)}
		</p>
		<SettingsSelect
			id={`${formId}-wilo-rules`}
			aria-describedby={`${formId}-wilo-rules-description`}
			bind:value={rules}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value={false}>{$i18n.t('Off')}</option>
			<option value={true}>{$i18n.t('On')}</option>
		</SettingsSelect>
		<label for={`${formId}-wilo-alerts`} class="block text-xs font-medium text-base-900 dark:text-base-100">
			{$i18n.t('Urgent email')}
		</label>
		<p id={`${formId}-wilo-alerts-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t(
				"For everyone who uses Wilo and connected Gmail. Every ten minutes during working hours, Wilo looks at each person's new email. When something cannot wait for the next morning brief, it says so in their chat with a suggestion and a draft reply: at most three times a day, not during a meeting, and never twice about the same email. It only reads. To let it read whole emails instead of previews, also allow get_thread in the Gmail connection."
			)}
		</p>
		<SettingsSelect
			id={`${formId}-wilo-alerts`}
			aria-describedby={`${formId}-wilo-alerts-description`}
			bind:value={alerts}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value={false}>{$i18n.t('Off')}</option>
			<option value={true}>{$i18n.t('On')}</option>
		</SettingsSelect>
		<label for={`${formId}-wilo-threads`} class="block text-xs font-medium text-base-900 dark:text-base-100">
			{$i18n.t('Threads for longer jobs')}
		</label>
		<p id={`${formId}-wilo-threads-description`} class="text-xs text-base-600 dark:text-base-400">
			{$i18n.t(
				"When someone asks for a longer job, such as a recap, Wilo works on it in a thread and shows a card with the result in its own chat. A thread is private like Wilo's chat and can only look things up. Later questions about the job continue the same thread until the person archives it. At most three run at once for each person. With Test, only the testers you choose get threads."
			)}
		</p>
		<SettingsSelect
			id={`${formId}-wilo-threads`}
			aria-describedby={`${formId}-wilo-threads-description`}
			bind:value={threads}
			disabled={status === 'busy'}
			on:change={() => (status = 'ready')}
		>
			<option value="off">{$i18n.t('Off')}</option>
			<option value="shadow">{$i18n.t('Test')}</option>
			<option value="on">{$i18n.t('On')}</option>
		</SettingsSelect>
		{#if threads === 'shadow'}
			<details class="text-xs text-base-600 dark:text-base-400" open>
				<summary class="cursor-pointer">
					{$i18n.t('Testers ({{count}})', {
						count: people.filter(({ id }) => testers.includes(id)).length
					})}
				</summary>
				<div class="mt-1 max-h-40 space-y-1 overflow-y-auto px-2">
					{#each people as person (person.id)}
						<label class="flex w-fit items-center gap-2">
							<input
								type="checkbox"
								class="accent-blue-500"
								value={person.id}
								disabled={status === 'busy'}
								bind:group={testers}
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
		<div class="flex flex-wrap items-center gap-2">
			<button
				type="button"
				class="flex h-7 shrink-0 items-center gap-1.5 rounded-lg bg-base-900 px-2.5 text-xs text-base-0 transition hover:bg-base-1000 disabled:opacity-60 dark:bg-base-100 dark:text-base-900 dark:hover:bg-base-0"
				disabled={status === 'busy'}
				on:click={save}
			>
				{$i18n.t('Save targets setting')}
			</button>
			{#if status === 'date-error' || status === 'save-error'}
				<p class="text-xs text-red-600 dark:text-red-400" role="alert">
					{status === 'date-error'
						? $i18n.t('Could not save. Write each date like 2027-01-31, then try again.')
						: $i18n.t('Could not save. Reload this page, choose the team again, then try again.')}
				</p>
			{:else}
				<p class="text-xs text-base-600 dark:text-base-400" role="status">
					{status === 'saved' ? $i18n.t('Saved.') : ''}
				</p>
			{/if}
		</div>
		{#if uncounted.length}
			<p class="text-xs text-base-600 dark:text-base-400" data-testid="wilo-uncounted">
				{$i18n.t('No team counts the requests of {{names}}, because they are in two teams side by side.', {
					names: uncounted.join(', ')
				})}
			</p>
		{/if}
	{/if}
</div>
